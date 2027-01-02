"""Regression tests for runtime defaults and lightweight database metrics."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import host.agent_orchestrator as agent_orchestrator_mod
import host.llm_gateway as llm_gateway_mod
import host.state_db as state_db_mod
from host.state_db import HostStateStore
from host.watchdog.service import SystemWatchdog


def test_watchdog_action_gate_is_opt_in_and_explicit_choice_persists(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    settings = store.get_settings()
    assert settings["watchdog_mode"] == "protect"
    assert settings["watchdog_redact_pii"] is True
    assert settings["watchdog_inbound_isolation"] is True
    assert settings["watchdog_action_gate"] is False
    assert SystemWatchdog(store=store).get_config().action_gate is False

    updated = store.update_settings({"watchdog_action_gate": True})
    assert updated["watchdog_action_gate"] is True
    assert store.get_settings()["watchdog_action_gate"] is True
    assert SystemWatchdog(store=store).get_config().action_gate is True


def test_pre_v2_watchdog_unrelated_update_does_not_silently_reenable_action_gate(tmp_path: Path) -> None:
    """Upgraded users whose secrets.json predates v2 must not see action_gate flip True on unrelated edits."""
    store = HostStateStore(data_dir=tmp_path)
    wd = SystemWatchdog(store=store)

    # Simulate legacy secrets.json from before watchdog_gate_default_v2.
    sec = store._read_secrets()
    sec["settings"]["watchdog_mode"] = "protect"
    sec["settings"]["watchdog_action_gate"] = True
    sec["settings"].pop("watchdog_gate_default_v2", None)
    store._write_secrets(sec)

    assert wd.get_config().action_gate is False

    # Changing an unrelated watchdog option must keep action_gate False (what the user saw).
    status_after = wd.update_config({"watchdog_log_allowed": True}, actor="host_api")
    assert status_after["config"]["watchdog_log_allowed"] is True
    assert status_after["config"]["watchdog_action_gate"] is False
    assert wd.get_config().action_gate is False
    assert store.get_settings()["watchdog_action_gate"] is False

    # Explicit opt-in still works and persists.
    status_enabled = wd.update_config({"watchdog_action_gate": True}, actor="host_api")
    assert status_enabled["config"]["watchdog_action_gate"] is True
    assert wd.get_config().action_gate is True


def test_db_metrics_report_connection_cost_and_connect_busy_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HostStateStore(data_dir=tmp_path)
    before = store.get_db_metrics()
    assert before["connections"] > 0
    assert isinstance(store.list_mail_tags(), list)
    after = store.get_db_metrics()
    assert after["connections"] > before["connections"]
    assert after["avg_ms"] >= 0
    assert after["max_ms"] >= 0
    assert after["busy_errors"] == 0

    def _raise_locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state_db_mod.sqlite3, "connect", _raise_locked)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        with store._connect():
            pass
    after_locked = store.get_db_metrics()
    assert after_locked["busy_errors"] == 1
    assert after_locked["connections"] == after["connections"] + 1


def test_refactored_facade_modules_export_primary_symbols_in_dunder_all() -> None:
    for mod, required in (
        (state_db_mod, ("HostStateStore", "redact_secret_values", "parse_api_keys")),
        (agent_orchestrator_mod, ("AgentOrchestrator", "ActiveRunState", "SYSTEM_PROMPT")),
        (llm_gateway_mod, ("UnifiedLLMGateway", "LLMHTTPError", "NormalizedLLMResponse")),
    ):
        exported = set(getattr(mod, "__all__", ()))
        for name in required:
            assert name in exported, f"{mod.__name__}.__all__ missing {name}"
            assert hasattr(mod, name), f"{mod.__name__} missing attribute {name}"
        for name in exported:
            assert hasattr(mod, name), f"{mod.__name__}.__all__ lists nonexistent {name}"


def test_auth_client_key_trusted_proxy_and_ws_origin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from host.auth import LoginThrottle, client_key, is_allowed_ws_origin

    # Direct untrusted peer (including RFC1918 LAN peer by default) cannot spoof X-Forwarded-For.
    monkeypatch.delenv("JINGHONG_TRUSTED_PROXIES", raising=False)
    untrusted_req = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.7"),
        headers={"x-forwarded-for": "1.2.3.4, 5.6.7.8"},
    )
    assert client_key(untrusted_req) == "198.51.100.7"
    lan_req = SimpleNamespace(
        client=SimpleNamespace(host="192.168.1.50"),
        headers={"x-forwarded-for": "8.8.8.8"},
    )
    assert client_key(lan_req) == "192.168.1.50"

    # Configured trusted proxy walks right-to-left and picks rightmost untrusted hop.
    monkeypatch.setenv("JINGHONG_TRUSTED_PROXIES", "127.0.0.0/8,172.18.0.0/16")
    proxied_req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "9.9.9.9, 203.0.113.42, 172.18.0.2"},
    )
    assert client_key(proxied_req) == "203.0.113.42"

    # WebSocket CSWSH Origin check allows same host, rejects cross-origin sites and malformed ports safely.
    assert is_allowed_ws_origin("http://127.0.0.1:10000", "127.0.0.1:10000") is True
    assert is_allowed_ws_origin("https://app.example.com", "127.0.0.1:10000", "app.example.com", "https") is True
    assert is_allowed_ws_origin("https://evil.example.com", "127.0.0.1:10000") is False
    assert is_allowed_ws_origin("https://evil.example.com:99999", "127.0.0.1:10000") is False
    assert is_allowed_ws_origin("https://evil.example.com:abc", "127.0.0.1:10000") is False
    assert is_allowed_ws_origin("", "127.0.0.1:10000") is True

    # LoginThrottle caps dictionary growth under spray attacks.
    th = LoginThrottle()
    th._MAX_KEYS = 8
    for i in range(20):
        th.record_failure(f"198.51.100.{i}")
    assert len(th._failures) <= 9


def test_event_hub_replay_and_ordered_delivery() -> None:
    from host.event_hub import EventHub

    hub = EventHub(replay_size=8)
    hub.emit("assistant_delta", {"run_id": "r1", "delta": "skip"})
    hub.emit("agent_event", {"run_id": "r1", "kind": "assistant_delta", "delta": "stream"})
    hub.emit("agent_event", {"run_id": "r1", "kind": "browser_frame", "b64": "xxx"})
    hub.emit("agent_event", {"run_id": "r1", "kind": "status_change"})
    seq1 = hub.current_seq
    hub.emit("agent_event", {"run_id": "r1", "kind": "reasoning_delta", "delta": "thought"})
    hub.emit("agent_event", {"run_id": "r1", "kind": "tool_end"})
    replayed = hub.replay_since(seq1)
    assert len(replayed) == 1
    assert '"tool_end"' in replayed[0]
    # Also verify streaming deltas never polluted earlier replay buffer slots.
    all_replayed = hub.replay_since(1)
    assert all('"assistant_delta"' not in p and '"browser_frame"' not in p for p in all_replayed)


def test_llm_prompt_caching_headers_and_static_schema_cache(tmp_path: Path) -> None:
    from host.llm_gateway import UnifiedLLMGateway
    from host.watchdog.service import SystemWatchdog

    store = HostStateStore(data_dir=tmp_path)
    gw = UnifiedLLMGateway(watchdog=SystemWatchdog(store=store))
    big_sys = "System instructions. " * 150  # >2048 chars
    tools = [
        {"name": f"tool_{i}", "description": f"Tool {i}", "parameters": {"type": "object", "properties": {}}}
        for i in range(5)
    ]
    _, _, anth_body = gw._build_anthropic_request(
        {"protocol": "anthropic_messages", "base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-5", "api_key": "k"},
        big_sys,
        [{"role": "user", "content": "turn 1"}, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "turn 2"}],
        tools,
        stream=False,
    )
    assert isinstance(anth_body["system"], list)
    assert anth_body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert anth_body["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    _, _, oai_body = gw._build_openai_chat_request(
        {"protocol": "openai_chat", "base_url": "https://api.openai.com/v1", "model": "gpt-4o", "api_key": "k", "prompt_cache_key": "jh:run_1"},
        big_sys,
        [{"role": "user", "content": "hello"}],
        tools,
        stream=False,
    )
    assert oai_body["prompt_cache_key"] == "jh:run_1"

    # Secret cache bumps cleanly on vault writes.
    v0 = store.secrets_version
    store.create_vault_entry(site="cache.test", kind="api_key", label="k1", account="u", secret="SuperSecretVal!9911")
    assert store.secrets_version > v0
    pairs = store.get_vault_secret_pairs()
    assert any(sec == "SuperSecretVal!9911" for _, sec in pairs)


def test_diagnostics_global_summary_and_zip_archive_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import zipfile
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    diag = app.state.orchestrator.diagnostics
    t1 = diag.mark_started("run_sum_1", "model", provider={"id": "p1", "model": "gpt-4o", "protocol": "openai_chat"}, estimated_tokens=100)
    diag.finish(t1, "ok", duration_ms=420, first_token_ms=95, usage={"prompt_tokens": 200, "completion_tokens": 50, "cached_tokens": 120})

    # Seed a sandbox deliverable file + saved run
    run_ws = store.sandbox_root / "workspace" / "run_sum_1"
    run_ws.mkdir(parents=True, exist_ok=True)
    (run_ws / "deliverable.txt").write_text("hello bundle", encoding="utf-8")
    store.save_agent_run(
        "run_sum_1",
        title="Bundle Test",
        provider_id="p1",
        status="completed",
        messages=[{"role": "user", "content": "hi"}],
        events=[],
    )

    with TestClient(app) as client:
        r_sum = client.get("/api/system/diagnostics/summary", params={"days": 7})
        assert r_sum.status_code == 200
        body = r_sum.json()
        assert body["total_calls"] == 1
        assert body["cached_tokens"] == 120
        assert body["cache_hit_rate"] == 0.6

        r_arch = client.get("/api/sandbox/fs/archive", params={"path": "/sandbox/workspace/run_sum_1"})
        assert r_arch.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_arch.content)) as zf:
            assert any(name.endswith("deliverable.txt") for name in zf.namelist())

        r_bundle = client.get("/api/agent/runs/run_sum_1/bundle")
        assert r_bundle.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_bundle.content)) as zf:
            names = zf.namelist()
            assert "diagnostics.json" in names
            assert "evidence_index.json" in names
            assert any(name.endswith("deliverable.txt") for name in names)

        # Verify Diagnostics busy_timeout override always restores 15000ms on pooled SQLite connections.
        with store._connect() as conn:
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            assert bt == 15000

        # Batch delete & status endpoints on vault
        e1 = store.create_vault_entry(site="b.test", kind="api_key", label="a", account="u1", secret="sec1_abcdef")
        e2 = store.create_vault_entry(site="b.test", kind="api_key", label="b", account="u2", secret="sec2_abcdef")
        r_st = client.post("/api/vault/entries/batch-status", json={"ids": [e1["id"], e2["id"]], "status": "expired"})
        assert r_st.status_code == 200 and r_st.json()["updated"] == 2
        r_filt = client.get("/api/vault/entries", params={"status": "expired"})
        assert len(r_filt.json()["entries"]) == 2
        r_del = client.post("/api/vault/entries/batch-delete", json={"ids": [e1["id"], e2["id"]]})
        assert r_del.status_code == 200 and r_del.json()["deleted"] == 2

        # Batch delete on mailboxes actually deletes local accounts
        imp = store.import_maildesk_accounts_records(
            [{"email": "batch_del@example.com", "client_id": "cid-1", "refresh_token": "rt-secret-token-1234"}]
        )
        assert imp["imported"] == 1
        r_mdel = client.post("/api/mail/accounts/batch-delete", json={"emails": ["batch_del@example.com", "batch_del@example.com"]})
        assert r_mdel.status_code == 200 and r_mdel.json()["deleted"] == 1 and r_mdel.json()["requested"] == 1

        # Credential proposal approval bumps secrets_version and scrubs newly approved secret immediately
        store.save_agent_run(
            "run_cred_1",
            title="Cred Scrub",
            provider_id="p1",
            status="completed",
            messages=[{"role": "assistant", "content": "saved SecretPass!987654"}],
            events=[],
        )
        prop = store.create_proposal(
            kind="credential",
            title="App login",
            site="cred.test",
            summary="captured",
            agent_label="agent",
            run_id="run_cred_1",
            payload={"site": "cred.test", "kind": "account", "label": "main", "account": "me", "status": "active"},
            secret="SecretPass!987654",
        )
        v_before = store.secrets_version
        store.approve_proposal(prop["id"], expected_hash=prop["content_hash"])
        assert store.secrets_version > v_before
        scrubbed_run = store.get_agent_run("run_cred_1")
        assert scrubbed_run is not None
        assert "SecretPass!987654" not in str(scrubbed_run["messages"])


def test_backup_restore_concurrent_worker_sees_new_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time
    from host import backup_manager
    from host.state_db import HostStateStore

    src_store = HostStateStore(data_dir=tmp_path / "src")
    src_store.create_document(site="after.test", title="After", summary="new", body_md="after body")
    exported = backup_manager.export_encrypted_backup(src_store, password="StrongBackupPass!123")

    store = HostStateStore(data_dir=tmp_path / "dst")
    store.create_document(site="before.test", title="Before", summary="old", body_md="before body")

    worker_ready = threading.Event()
    swap_entered = threading.Event()
    worker_attempting = threading.Event()
    worker_after_titles: list[str] = []
    worker_errors: list[BaseException] = []

    orig_replace = backup_manager._atomic_replace_sqlite

    def _slow_replace(src_db: Path, dst_db: Path, *, keep_src: bool = False) -> None:
        swap_entered.set()
        worker_attempting.wait(timeout=2.0)
        time.sleep(0.05)  # Give worker time to block on _conn_pool_cond during swap.
        orig_replace(src_db, dst_db, keep_src=keep_src)

    monkeypatch.setattr(backup_manager, "_atomic_replace_sqlite", _slow_replace)

    def _read_titles_direct() -> list[str]:
        with store._connect() as conn:
            return [str(r["title"]) for r in conn.execute("SELECT title FROM research_documents").fetchall()]

    def _worker() -> None:
        try:
            # Prime this worker thread's pooled SQLite connection on the pre-restore DB.
            assert _read_titles_direct() == ["Before"]
            worker_ready.set()
            assert swap_entered.wait(timeout=3.0)
            # Trigger a concurrent _connect() mid-swap: must block until atomic swap finishes,
            # then open a fresh connection on the restored DB rather than reusing the old inode.
            worker_attempting.set()
            mid_titles = _read_titles_direct()
            after_titles = _read_titles_direct()
            worker_after_titles.extend(after_titles)
            assert mid_titles == ["After"]
        except BaseException as exc:  # pragma: no cover
            worker_errors.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert worker_ready.wait(timeout=3.0)
    backup_manager.import_encrypted_backup(
        store,
        bundle=exported["bundle"],
        password="StrongBackupPass!123",
        mode="replace",
    )
    t.join(timeout=5.0)
    assert not worker_errors, f"worker failed: {worker_errors!r}"
    assert [d["title"] for d in store.list_documents()] == ["After"]
    assert worker_after_titles == ["After"]


@pytest.mark.asyncio
async def test_event_hub_backpressure_protects_critical_events() -> None:
    import asyncio
    import json
    from host.event_hub import EventHub

    # 1. Mixed droppable + critical events: evict droppable deltas, preserve critical events in order.
    hub1 = EventHub(client_queue_size=32, replay_size=64)
    hub1.bind_loop(asyncio.get_running_loop())
    gate1 = asyncio.Event()
    sent1: list[dict] = []
    closed1: list[int] = []

    class _SlowWS:
        def __init__(self, gate: asyncio.Event, sent: list[dict], closed: list[int]) -> None:
            self._gate = gate
            self._sent = sent
            self._closed = closed

        async def send_text(self, text: str) -> None:
            await self._gate.wait()
            self._sent.append(json.loads(text))

        async def close(self, code: int = 1000) -> None:
            self._closed.append(code)

    ws1 = _SlowWS(gate1, sent1, closed1)
    hub1.register(ws1)  # type: ignore[arg-type]
    hub1.emit("agent_event", {"kind": "reference_requested", "request_id": "req_1"})
    for i in range(35):
        hub1.emit("agent_event", {"kind": "assistant_delta", "text": f"d{i}"})
    hub1.emit("agent_event", {"kind": "waiting_for_human", "prompt": "confirm"})
    gate1.set()
    await asyncio.sleep(0.05)
    kinds1 = [m["data"].get("kind") for m in sent1]
    assert "reference_requested" in kinds1
    assert "waiting_for_human" in kinds1
    assert kinds1.index("reference_requested") < kinds1.index("waiting_for_human")
    assert closed1 == []
    hub1.unregister(ws1)  # type: ignore[arg-type]

    # 2. Pure critical-event saturation: disconnect slow client (1013) instead of silently dropping events.
    hub2 = EventHub(client_queue_size=32, replay_size=64)
    hub2.bind_loop(asyncio.get_running_loop())
    gate2 = asyncio.Event()
    sent2: list[dict] = []
    closed2: list[int] = []
    ws2 = _SlowWS(gate2, sent2, closed2)
    hub2.register(ws2)  # type: ignore[arg-type]
    await asyncio.sleep(0)  # Let sender task park on the first frame if any
    hub2.emit("agent_event", {"kind": "reference_requested", "request_id": "req_must_not_vanish"})
    for i in range(34):
        hub2.emit("run_updated", {"run_id": f"r{i}", "status": "running"})
    await asyncio.sleep(0.05)
    assert ws2 not in hub2.clients
    assert closed2 == [1013]

    # 3. Replay gap triggers explicit `resync_required`.
    hub3 = EventHub(client_queue_size=32, replay_size=32)
    hub3.bind_loop(asyncio.get_running_loop())
    for i in range(40):
        hub3.emit("run_updated", {"run_id": f"r{i}"})
    gate3 = asyncio.Event()
    gate3.set()
    sent3: list[dict] = []
    closed3: list[int] = []
    ws3 = _SlowWS(gate3, sent3, closed3)
    hub3.register(ws3)  # type: ignore[arg-type]
    hub3.replay_to_client(ws3, 1)  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert any(m.get("event") == "resync_required" for m in sent3)
    hub3.unregister(ws3)  # type: ignore[arg-type]


def test_watchdog_secret_cache_recovers_after_transient_db_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    from host.state_db import HostStateStore
    from host.watchdog import SystemWatchdog

    store = HostStateStore(data_dir=tmp_path)
    store.create_vault_entry(site="wd.test", kind="api_key", label="k", account="u", secret="TransientSecret!8822")
    wd = SystemWatchdog(store=store)

    orig_loader = store.get_vault_secret_pairs_checked
    fail_once = {"fail": True}

    def _flaky_loader():
        if fail_once["fail"]:
            raise sqlite3.OperationalError("database is locked")
        return orig_loader()

    monkeypatch.setattr(store, "get_vault_secret_pairs_checked", _flaky_loader)
    during_err = wd.collect_known_secrets()
    assert not any(v == "TransientSecret!8822" for _, v in during_err)

    # DB recovers without secrets_version changing: the SAME watchdog instance must recover the secret.
    fail_once["fail"] = False
    after_recover = wd.collect_known_secrets()
    assert any(v == "TransientSecret!8822" for _, v in after_recover)


@pytest.mark.asyncio
async def test_llm_pool_refcounting_cookie_isolation_and_prompt_cache_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import httpx
    from host.llm_gateway import UnifiedLLMGateway, _NoOpCookieJar

    gw = UnifiedLLMGateway()
    try:
        # 1. Timeout changes share the same underlying pooled client; 13+ concurrent clients never close an active one.
        prov_a = {"id": "prov_a", "protocol": "openai_chat", "base_url": "https://api.example.test/v1", "model": "gpt-4o"}
        prov_b = {"id": "prov_b", "protocol": "openai_chat", "base_url": "https://api.example.test/v1", "model": "gpt-4o"}
        async with gw._acquire_client(prov_a, 25.0) as c_a1, gw._acquire_client(prov_a, 150.0) as c_a2:
            assert c_a1._client is c_a2._client
            assert c_a1._timeout == 25.0 and c_a2._timeout == 150.0
            async with gw._acquire_client(prov_b, 25.0) as c_b:
                assert c_b._client is not c_a1._client
                assert isinstance(c_a1._client.cookies.jar, _NoOpCookieJar)
                assert isinstance(c_b._client.cookies.jar, _NoOpCookieJar)

        async with contextlib.AsyncExitStack() as stack:
            held = []
            for idx in range(14):
                p = {"id": f"prov_{idx}", "protocol": "openai_chat", "base_url": "https://api.example.test/v1", "model": "gpt-4o"}
                client = await stack.enter_async_context(gw._acquire_client(p, 30.0))
                held.append(client)
            assert all(not c.is_closed for c in held)
    finally:
        await gw.aclose()

    # 2. Prompt cache flags reach the wire in both `complete()` and `stream_complete()`.
    captured_bodies: list[dict] = []

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = ""

        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def json(self) -> dict:
            return self._payload

        async def aread(self) -> bytes:
            import json
            return json.dumps(self._payload).encode("utf-8")

    class _FakeClient:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url: str, *, headers=None, json=None, **_kw):
            captured_bodies.append(json)
            if "/messages" in url:
                return _FakeResp({"content": [{"type": "text", "text": "ok"}], "model": "claude-sonnet-4-5", "usage": {"input_tokens": 10, "output_tokens": 5}})
            return _FakeResp({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "model": "gpt-4o", "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

        @contextlib.asynccontextmanager
        async def stream(self, method: str, url: str, *, headers=None, json=None, **_kw):
            captured_bodies.append(json)
            if "/messages" in url:
                yield _FakeResp({"content": [{"type": "text", "text": "ok"}], "model": "claude-sonnet-4-5", "usage": {"input_tokens": 10, "output_tokens": 5}})
            else:
                yield _FakeResp({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "model": "gpt-4o", "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    gw2 = UnifiedLLMGateway()
    big_sys = "S" * 3000
    anth_prov = {
        "protocol": "anthropic_messages",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
        "api_key": "sk-ant-test",
        "prompt_cache": True,
    }
    oai_prov = {
        "protocol": "openai_chat",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "api_key": "sk-oai-test",
        "prompt_cache": True,
        "prompt_cache_key": "jh:run_wire_1",
    }
    await gw2.complete(anth_prov, system_prompt=big_sys, messages=[{"role": "user", "content": "hi"}], tools=[])
    await gw2.stream_complete(anth_prov, system_prompt=big_sys, messages=[{"role": "user", "content": "hi"}], tools=[])
    await gw2.complete(oai_prov, system_prompt=big_sys, messages=[{"role": "user", "content": "hi"}], tools=[])
    await gw2.stream_complete(oai_prov, system_prompt=big_sys, messages=[{"role": "user", "content": "hi"}], tools=[])

    assert isinstance(captured_bodies[0]["system"], list)
    assert captured_bodies[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert isinstance(captured_bodies[1]["system"], list)
    assert captured_bodies[1]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert captured_bodies[2]["prompt_cache_key"] == "jh:run_wire_1"
    assert captured_bodies[3]["prompt_cache_key"] == "jh:run_wire_1"


def test_zip_archive_reports_truncation_headers_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import zipfile
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    folder = store.sandbox_root / "workspace" / "big_pack"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "small.txt").write_text("ok", encoding="utf-8")
    # Create a 51 MiB sparse file so stat().st_size exceeds the 50 MiB cap instantaneously.
    big_file = folder / "oversized.bin"
    with big_file.open("wb") as f:
        f.truncate(51 * 1024 * 1024)

    with TestClient(app) as client:
        resp = client.get("/api/sandbox/fs/archive", params={"path": "/sandbox/workspace/big_pack"})
        assert resp.status_code == 200
        assert resp.headers.get("X-Archive-Truncated") == "1"
        assert resp.headers.get("X-Archive-Included-Count") == "1"
        assert resp.headers.get("X-Archive-Skipped-Count") == "1"
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = zf.namelist()
            assert "big_pack/small.txt" in names
            assert "big_pack/oversized.bin" not in names
            assert "ARCHIVE_MANIFEST_WARNINGS.txt" in names
            warning_txt = zf.read("ARCHIVE_MANIFEST_WARNINGS.txt").decode("utf-8")
            assert "big_pack/oversized.bin" in warning_txt
            assert "max_bytes" in warning_txt


@pytest.mark.asyncio
async def test_reconcile_boot_health_reloads_peers_and_verifies_versions(tmp_path: Path) -> None:
    import json
    from host.app_updater import AppReleaseChecker

    calls: list[tuple[str, str, str]] = []

    class _FakeDockerMgr:
        def __init__(self, sb_ver_override: str = "") -> None:
            self._sb_ver_override = sb_ver_override

        async def sandbox_rpc(self, method: str, endpoint: str, timeout: float = 10.0):
            calls.append(("sandbox", method, endpoint))
            return {
                "status": "ok",
                "version": self._sb_ver_override or updater.current_version,
                "code_root": str(updater.project_root),
            }

        async def gateway_request(self, method: str, endpoint: str, timeout: float = 10.0):
            calls.append(("gateway", method, endpoint))
            return {
                "gateway": "ok",
                "sandbox_reachable": True,
                "version": updater.current_version,
                "code_root": str(updater.project_root),
            }

    updater = AppReleaseChecker(tmp_path / "code", data_dir=tmp_path / "data", docker_mgr=_FakeDockerMgr())
    (updater.releases_dir / "v9.9.9-bad").mkdir(parents=True, exist_ok=True)
    updater._flip_current_symlink("v9.9.9-bad")
    updater.pending_boot_path.write_text(
        json.dumps({"target_release_id": "v9.9.9-bad", "rollback_release_id": "", "version": "9.9.9"}),
        encoding="utf-8",
    )

    rb = await updater.reconcile_boot_health(peer_timeout_sec=0.15)
    assert rb is not None
    assert rb["action"] == "auto_rollback"
    assert rb["consistent"] is True
    assert not updater.current_link.exists() and not updater.current_link.is_symlink()
    assert ("sandbox", "POST", "internal/reload") in calls
    assert ("gateway", "POST", "internal/reload") in calls

    # Also verify mismatch detection when sandbox reports a stale version after rollback.
    updater.docker_mgr = _FakeDockerMgr(sb_ver_override="9.9.9")
    updater.pending_boot_path.write_text(
        json.dumps({"target_release_id": "v9.9.9-bad", "rollback_release_id": "", "version": "9.9.9"}),
        encoding="utf-8",
    )
    rb_mismatch = await updater.reconcile_boot_health(peer_timeout_sec=0.15)
    assert rb_mismatch is not None
    assert rb_mismatch["consistent"] is False
    assert rb_mismatch["pending_recovery"] is True
    assert updater.has_pending_recovery() is True
    assert any("version mismatch" in w for w in rb_mismatch["services"]["warnings"])


def test_vault_scrub_does_not_advance_watermark_on_evidence_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from host.evidence_store import EvidenceStore
    from host.state_db import HostStateStore

    store = HostStateStore(data_dir=tmp_path)
    store.create_vault_entry(site="ev.test", kind="api_key", label="k", account="u", secret="EvSecretValue!9090")
    ev_dir = store.data_dir / "tool_evidence" / "run_ev_err"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_file = ev_dir / "ev_abcd1234.json"
    ev_file.write_text(json.dumps({"evidence_id": "ev_abcd1234", "payload": "leak EvSecretValue!9090"}), encoding="utf-8")

    orig_write = EvidenceStore._write_json_atomic
    fail_flag = {"fail": True}

    def _flaky_write(fp: Path, record: dict) -> None:
        if fail_flag["fail"]:
            raise OSError("simulated disk write error")
        orig_write(fp, record)

    monkeypatch.setattr(EvidenceStore, "_write_json_atomic", staticmethod(_flaky_write))
    watermark_path = store.data_dir / ".vault_scrub_watermark"

    r1 = store.scrub_vault_secrets_from_runs(if_changed_only=True)
    assert r1["failed_files"] == 1
    assert not watermark_path.exists()
    assert "EvSecretValue!9090" in ev_file.read_text(encoding="utf-8")

    # After disk error clears, next startup scrub MUST retry (not skip!) and advance watermark.
    fail_flag["fail"] = False
    r2 = store.scrub_vault_secrets_from_runs(if_changed_only=True)
    assert r2["failed_files"] == 0
    assert r2["scrubbed_evidence"] == 1
    assert watermark_path.is_file()
    assert "EvSecretValue!9090" not in ev_file.read_text(encoding="utf-8")

    # Subsequent startup scrub with unchanged vault now skips cleanly.
    r3 = store.scrub_vault_secrets_from_runs(if_changed_only=True)
    assert r3.get("skipped") == 1


def test_sqlite_swap_timeout_aborts_and_protects_open_write_tx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from host import backup_manager
    from host.state_db import HostStateStore

    src_store = HostStateStore(data_dir=tmp_path / "src")
    src_store.create_document(site="after.test", title="After", summary="new", body_md="after")
    exported = backup_manager.export_encrypted_backup(src_store, password="StrongBackupPass!123")

    store = HostStateStore(data_dir=tmp_path / "dst")
    store.create_document(site="before.test", title="Before", summary="old", body_md="before")

    tx_open = threading.Event()
    allow_commit = threading.Event()
    tx_errors: list[BaseException] = []

    def _long_writer() -> None:
        try:
            with store._connect(immediate=True) as conn:
                conn.execute(
                    "INSERT INTO research_documents (id, site, title, summary, body_md, tags_json, confidence, source_run_id, evidence_json, created_at, updated_at) "
                    "VALUES ('doc_inflight', 'live.test', 'InFlight', 's', 'b', '[]', 'high', '', '[]', 1.0, 1.0)"
                )
                tx_open.set()
                assert allow_commit.wait(timeout=3.0)
        except BaseException as exc:  # pragma: no cover
            tx_errors.append(exc)

    t = threading.Thread(target=_long_writer, daemon=True)
    t.start()
    assert tx_open.wait(timeout=3.0)

    # Short drain_timeout MUST abort the restore rather than force-swapping underneath the open write tx.
    orig_suspend = store.suspend_connections_for_swap
    monkeypatch.setattr(store, "suspend_connections_for_swap", lambda **kw: orig_suspend(drain_timeout=0.05))
    with pytest.raises(backup_manager.BackupRestoreError, match="活动连接"):
        backup_manager.import_encrypted_backup(
            store,
            bundle=exported["bundle"],
            password="StrongBackupPass!123",
            mode="replace",
        )

    # Suspension must have been cleanly lifted even after timeout abort.
    assert store._pool_suspended is False
    assert not list(store.data_dir.glob(".secrets.restore_*.tmp"))
    allow_commit.set()
    t.join(timeout=3.0)
    assert not tx_errors, f"in-flight write tx failed: {tx_errors!r}"
    titles = sorted(d["title"] for d in store.list_documents())
    assert titles == ["Before", "InFlight"]


@pytest.mark.asyncio
async def test_event_hub_replay_overflow_resync_and_cross_thread_order() -> None:
    import asyncio
    import json
    import threading
    from host.event_hub import EventHub

    # 1. P1-2: 513 pending critical events (seq 2..514) > 512 client queue must emit `resync_required` instead of 1013 disconnect loop.
    hub = EventHub(client_queue_size=512, replay_size=1024)
    hub.bind_loop(asyncio.get_running_loop())
    for i in range(514):
        hub.emit("run_updated", {"run_id": f"r{i}"})

    sent: list[dict] = []
    closed: list[int] = []

    class _RecordingWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

        async def close(self, code: int = 1000) -> None:
            closed.append(code)

    ws = _RecordingWS()
    hub.register(ws)  # type: ignore[arg-type]
    hub.replay_to_client(ws, 1)  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert closed == []
    assert ws in hub.clients
    assert len(sent) == 1
    assert sent[0]["event"] == "resync_required"
    assert sent[0]["data"]["reason"] == "replay_overflow"
    assert sent[0]["data"]["pending_count"] == 513
    assert sent[0]["hub_seq"] == 514
    hub.unregister(ws)  # type: ignore[arg-type]

    # 2. P2-1: Cross-thread emit followed immediately by loop-thread emit preserves strict monotonic order [1, 2, 3].
    hub2 = EventHub(client_queue_size=64, replay_size=64)
    hub2.bind_loop(asyncio.get_running_loop())
    ordered_sent: list[int] = []

    class _OrderWS:
        async def send_text(self, text: str) -> None:
            ordered_sent.append(int(json.loads(text)["hub_seq"]))

        async def close(self, code: int = 1000) -> None:
            pass

    ws2 = _OrderWS()
    hub2.register(ws2)  # type: ignore[arg-type]
    hub2.emit("run_updated", {"step": 1})

    bg_done = threading.Event()

    def _bg_emit() -> None:
        hub2.emit("run_updated", {"step": 2})
        bg_done.set()

    t = threading.Thread(target=_bg_emit, daemon=True)
    t.start()
    assert bg_done.wait(timeout=2.0)
    # Emit event 3 directly on the event loop BEFORE yielding to the scheduled background callback.
    hub2.emit("run_updated", {"step": 3})
    await asyncio.sleep(0.05)
    t.join(timeout=2.0)
    assert ordered_sent == [1, 2, 3]
    hub2.unregister(ws2)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_hot_update_enforces_target_version_and_bounded_rollback_recovery(tmp_path: Path) -> None:
    import json
    from host.app_updater import AppReleaseChecker

    code_dir = tmp_path / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    (code_dir / "VERSION").write_text("1.8.2\n", encoding="utf-8")

    # Problem A: sandbox & gateway still report 1.8.2 when upgrading to 1.8.3 -> must FAIL & roll back.
    class _StaleVersionDockerMgr:
        async def sandbox_rpc(self, method: str, endpoint: str, timeout: float = 10.0):
            return {"status": "ok", "version": "1.8.2", "release_id": ""}

        async def gateway_request(self, method: str, endpoint: str, timeout: float = 10.0):
            return {"gateway": "ok", "sandbox_reachable": True, "version": "1.8.2", "release_id": ""}

    reloaded_self = {"called": False}

    async def _self_hook() -> None:
        reloaded_self["called"] = True

    updater = AppReleaseChecker(
        code_dir,
        data_dir=tmp_path / "data",
        docker_mgr=_StaleVersionDockerMgr(),
        self_reload_hook=_self_hook,
    )
    (updater.releases_dir / "v1.8.3_test").mkdir(parents=True, exist_ok=True)
    updater._flip_current_symlink("v1.8.3_test")
    with pytest.raises(RuntimeError, match="version mismatch"):
        await updater._coordinated_reload(
            action="update",
            target_version="1.8.3",
            target_release_id="v1.8.3_test",
            rollback_release_id=None,
            peer_timeout_sec=0.12,
        )
    assert reloaded_self["called"] is False
    assert not updater.current_link.exists() and not updater.current_link.is_symlink()
    assert (updater.last_update_result or {}).get("version") != "1.8.3"

    # Problem B: prior overlay `old` exists, new overlay `bad` failed & workbench fell back to image (1.8.2).
    # `current` must align with workbench's image (None, NOT `old`), keep `.pending_boot.json` while peer fails,
    # and converge cleanly once peer recovers (with bounded retry cap).
    (updater.releases_dir / "old").mkdir(parents=True, exist_ok=True)
    (updater.releases_dir / "old" / "VERSION").write_text("1.8.3\n", encoding="utf-8")
    (updater.releases_dir / "bad").mkdir(parents=True, exist_ok=True)
    updater._flip_current_symlink("bad")
    updater.pending_boot_path.write_text(
        json.dumps({"target_release_id": "bad", "rollback_release_id": "old", "version": "1.8.4", "max_attempts": 3}),
        encoding="utf-8",
    )

    peer_state = {"version": "1.8.4", "release_id": "bad"}

    class _RecoveringDockerMgr:
        async def sandbox_rpc(self, method: str, endpoint: str, timeout: float = 10.0):
            return {"status": "ok", "version": peer_state["version"], "release_id": peer_state["release_id"]}

        async def gateway_request(self, method: str, endpoint: str, timeout: float = 10.0):
            return {
                "gateway": "ok",
                "sandbox_reachable": True,
                "version": peer_state["version"],
                "release_id": peer_state["release_id"],
            }

    updater.docker_mgr = _RecoveringDockerMgr()
    r1 = await updater.reconcile_boot_health(peer_timeout_sec=0.12)
    assert r1 is not None
    assert r1["consistent"] is False
    assert r1["pending_recovery"] is True
    assert r1["attempts"] == 1
    assert not updater.current_link.exists() and not updater.current_link.is_symlink()
    assert updater.pending_boot_path.is_file()
    assert updater.has_pending_recovery() is True

    # Peer recovers to image (1.8.2, release_id="") on retry #2: converges and clears pending sentinel.
    peer_state["version"] = "1.8.2"
    peer_state["release_id"] = ""
    r2 = await updater.reconcile_boot_health(peer_timeout_sec=0.12)
    assert r2 is not None
    assert r2["consistent"] is True
    assert r2["pending_recovery"] is False
    assert not updater.pending_boot_path.exists()
    assert updater.has_pending_recovery() is False


def test_incomplete_secret_decryption_does_not_poison_cache_or_scrub_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from host.state_db import HostStateStore
    from host.watchdog import SystemWatchdog

    store = HostStateStore(data_dir=tmp_path)
    store.create_vault_entry(site="synth.test", kind="api_key", label="k", account="u", secret="SynthVaultKey!5566")
    ev_dir = store.data_dir / "tool_evidence" / "run_synth_ev"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_file = ev_dir / "ev_99887766.json"
    ev_file.write_text(json.dumps({"evidence_id": "ev_99887766", "payload": "leak SynthVaultKey!5566"}), encoding="utf-8")

    wd = SystemWatchdog(store=store)
    orig_decrypt = store.decrypt_secret
    broken = {"on": True}

    def _flaky_decrypt(token: str) -> str:
        if broken["on"]:
            raise ValueError("simulated decrypt failure")
        return orig_decrypt(token)

    monkeypatch.setattr(store, "decrypt_secret", _flaky_decrypt)

    # During decryption failure: neither watchdog cache nor store secret cache nor scrub watermark may advance.
    assert not any(v == "SynthVaultKey!5566" for _, v in wd.collect_known_secrets())
    scrub1 = store.scrub_vault_secrets_from_runs(if_changed_only=True)
    assert scrub1["incomplete_secrets"] is True
    assert scrub1["failed_secret_reads"] == 1
    assert not (store.data_dir / ".vault_scrub_watermark").exists()
    assert "SynthVaultKey!5566" in ev_file.read_text(encoding="utf-8")

    # Once decryption recovers (WITHOUT bumping secrets_version): watchdog & scrub immediately recover.
    broken["on"] = False
    assert any(v == "SynthVaultKey!5566" for _, v in wd.collect_known_secrets())
    scrub2 = store.scrub_vault_secrets_from_runs(if_changed_only=True)
    assert scrub2["incomplete_secrets"] is False
    assert scrub2["scrubbed_evidence"] == 1
    assert (store.data_dir / ".vault_scrub_watermark").is_file()
    assert "SynthVaultKey!5566" not in ev_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_llm_pool_concurrent_eviction_reuses_single_client_without_leak() -> None:
    import asyncio
    from host.llm_gateway import UnifiedLLMGateway

    gw = UnifiedLLMGateway()
    try:
        # Fill pool to capacity (12 idle clients).
        for idx in range(12):
            p = {"id": f"fill_{idx}", "protocol": "openai_chat", "base_url": "https://api.example.test/v1", "model": "gpt-4o"}
            async with gw._acquire_client(p, 30.0):
                pass

        # Slow down eviction of the oldest idle client to widen the old async-await race window.
        loop = asyncio.get_running_loop()
        loop_pool = gw._http_clients[loop]
        oldest_entry = min(loop_pool.values(), key=lambda e: e.last_used)
        orig_aclose = oldest_entry.client.aclose

        async def _slow_aclose() -> None:
            await asyncio.sleep(0.03)
            await orig_aclose()

        oldest_entry.client.aclose = _slow_aclose  # type: ignore[method-assign]

        target_prov = {"id": "concurrent_13", "protocol": "openai_chat", "base_url": "https://api.example.test/v1", "model": "gpt-4o"}
        clients_seen = []

        async def _acquire_once():
            async with gw._acquire_client(target_prov, 30.0) as c:
                clients_seen.append(c._client)
                await asyncio.sleep(0.02)

        await asyncio.gather(_acquire_once(), _acquire_once())
        assert len(clients_seen) == 2
        assert clients_seen[0] is clients_seen[1]
    finally:
        await gw.aclose()
    assert clients_seen[0].is_closed is True


def test_run_bundle_paginates_diagnostics_and_reports_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json
    import zipfile
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    diag = app.state.orchestrator.diagnostics
    rid = "run_bundle_205"
    store.save_agent_run(
        rid,
        title="Bundle 205",
        provider_id="p1",
        status="completed",
        messages=[{"role": "user", "content": "hi"}],
        events=[],
    )
    for idx in range(205):
        t = diag.mark_started(
            rid,
            "model",
            step=idx + 1,
            provider={"id": "p1", "model": "gpt-4o", "protocol": "openai_chat"},
            estimated_tokens=50,
        )
        diag.finish(t, "ok", duration_ms=10, usage={"prompt_tokens": 10, "completion_tokens": 5})

    with TestClient(app) as client:
        r_ok = client.get(f"/api/agent/runs/{rid}/bundle")
        assert r_ok.status_code == 200
        assert r_ok.headers.get("X-Archive-Truncated") == "0"
        with zipfile.ZipFile(io.BytesIO(r_ok.content)) as zf:
            diag_payload = json.loads(zf.read("diagnostics.json").decode("utf-8"))
            assert len(diag_payload["items"]) == 205
            assert diag_payload["total"] == 205
            assert diag_payload["exported"] == 205
            assert diag_payload["truncated"] is False

        # Diagnostics read exception MUST surface in headers and ARCHIVE_MANIFEST_WARNINGS.txt.
        def _boom(*_a, **_kw):
            raise RuntimeError("simulated diagnostics db failure")

        monkeypatch.setattr(diag, "list_traces", _boom)
        r_err = client.get(f"/api/agent/runs/{rid}/bundle")
        assert r_err.status_code == 200
        assert r_err.headers.get("X-Archive-Truncated") == "1"
        assert int(r_err.headers.get("X-Archive-Skipped-Count") or "0") >= 1
        with zipfile.ZipFile(io.BytesIO(r_err.content)) as zf:
            assert "ARCHIVE_MANIFEST_WARNINGS.txt" in zf.namelist()
            warn = zf.read("ARCHIVE_MANIFEST_WARNINGS.txt").decode("utf-8")
            assert "diagnostics.json" in warn
            assert "read_error" in warn


def test_restore_blocks_diagnostic_writes_from_snapshot_until_swap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import secrets
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from host import backup_manager
    from host.ai_diagnostics import Diagnostics

    store = HostStateStore(data_dir=tmp_path)
    diagnostics = Diagnostics(store)
    diagnostics.ensure_schema()
    password = secrets.token_urlsafe(20)
    backup = backup_manager.export_encrypted_backup(store, password=password)
    original_copy = backup_manager._sqlite_copy_db
    started = threading.Event()
    committed = threading.Event()

    def write_trace() -> None:
        started.set()
        trace = diagnostics.mark_started("run_merge", "model")
        diagnostics.finish(trace, "ok", duration_ms=1)
        committed.set()

    with ThreadPoolExecutor(max_workers=1) as workers:
        def snapshot(source: Path, destination: Path) -> None:
            original_copy(source, destination)
            if source == store.db_path:
                workers.submit(write_trace)
                assert started.wait(2)
                assert not committed.wait(0.1)

        monkeypatch.setattr(backup_manager, "_sqlite_copy_db", snapshot)
        result = backup_manager.import_encrypted_backup(store, bundle=backup["bundle"], password=password)
        assert result["ok"] and committed.wait(3)
    assert diagnostics.list_traces("run_merge")["total"] == 1


def test_restore_cleans_partial_secrets_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import secrets
    from host import backup_manager

    store = HostStateStore(data_dir=tmp_path)
    password = secrets.token_urlsafe(20)
    backup = backup_manager.export_encrypted_backup(store, password=password)
    original_dump = backup_manager.json.dump

    def fail_staging(payload, stream, **kwargs):
        if list(tmp_path.glob(".secrets.restore_*.tmp")):
            stream.write("{")
            raise OSError("staging interrupted")
        return original_dump(payload, stream, **kwargs)

    monkeypatch.setattr(backup_manager.json, "dump", fail_staging)
    with pytest.raises(backup_manager.BackupRestoreError, match="staging interrupted"):
        backup_manager.import_encrypted_backup(store, bundle=backup["bundle"], password=password)
    assert not list(tmp_path.glob(".secrets.restore_*.tmp"))
    assert not store._pool_suspended


def test_incomplete_redaction_hides_audits_history_and_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import secrets
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    token = secrets.token_hex(11)
    store.create_vault_entry(site="unit.test", kind="api_key", label="test", account="test", secret=token)
    store.log_audit("redaction_test", "check", {"info": "note " + token})
    store.save_agent_run("run_redact", title="test", provider_id="p", status="completed",
                         messages=[{"role": "user", "content": token}], events=[])
    app.state.orchestrator.evidence.put("run_redact", {"text": token}, tool="test")
    assert token not in str(store.list_audit_logs())

    def unreadable(value: str) -> str:
        raise ValueError("unreadable")

    with TestClient(app) as client:
        store.bump_secrets_version()
        with monkeypatch.context() as fault:
            fault.setattr(store, "decrypt_secret", unreadable)
            pairs, complete, failed = store.get_vault_secret_pairs_checked()
            assert not complete and failed == 1 and token in dict(pairs).values()
            logs = store.list_audit_logs(category="redaction_test")
            assert logs["logs"][0]["detail"] == {"redacted": True}
            assert store.list_audit_logs(query=token)["total"] == 0
            for suffix in ("", "/evidence"):
                response = client.get("/api/agent/runs/run_redact" + suffix)
                assert response.status_code == 503 and token not in response.text
        response = client.get("/api/agent/runs/run_redact")
        assert response.status_code == 200 and token not in response.text
        assert "info" in store.list_audit_logs(category="redaction_test")["logs"][0]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_release", [None, "old"])
async def test_failed_peer_rollback_retries_on_original_release(tmp_path: Path, prior_release: str | None) -> None:
    from host.app_updater import AppReleaseChecker

    class Peers:
        available = False

        async def sandbox_rpc(self, method, endpoint, timeout):
            if updater.current_link.resolve().name == "new":
                return {"status": "ok", "version": "1.8.3", "release_id": "new"}
            if not self.available:
                raise RuntimeError("sandbox rollback unavailable")
            return {"status": "ok", "version": "1.8.2", "release_id": prior_release or ""}

        async def gateway_request(self, method, endpoint, timeout):
            if not self.available:
                raise RuntimeError("gateway unavailable")
            return {"gateway": "ok", "sandbox_reachable": True, "version": "1.8.2", "release_id": prior_release or ""}

    peers = Peers()
    data = tmp_path / "data"
    releases = data / "app_runtime" / "releases"
    root = releases / prior_release if prior_release else tmp_path / "image"
    root.mkdir(parents=True)
    (root / "VERSION").write_text("1.8.2")
    (releases / "new").mkdir(parents=True)
    updater = AppReleaseChecker(root, data_dir=data, docker_mgr=peers)
    updater._flip_current_symlink("new")
    with pytest.raises(RuntimeError, match="自动回滚未完成"):
        await updater._coordinated_reload(action="update", target_version="1.8.3", target_release_id="new",
                                          rollback_release_id=prior_release, peer_timeout_sec=0.1)
    assert updater.has_pending_recovery()
    assert not updater.last_update_result["consistent"]
    assert updater.current_release_id == (prior_release or "")
    updater = AppReleaseChecker(root, data_dir=data, docker_mgr=peers)
    peers.available = True
    result = await updater.reconcile_boot_health(peer_timeout_sec=0.1)
    assert result and result["consistent"] and result["attempts"] == 2
    assert not updater.pending_boot_path.exists()
    assert updater.current_release_id == (prior_release or "")


@pytest.mark.asyncio
async def test_cancel_during_eviction_releases_both_clients() -> None:
    import asyncio
    from host.llm_gateway import UnifiedLLMGateway

    gateway = UnifiedLLMGateway()
    for index in range(12):
        async with gateway._acquire_client({"id": str(index)}, 10):
            pass
    pool = gateway._http_clients[asyncio.get_running_loop()]
    oldest = min(pool.values(), key=lambda entry: entry.last_used).client
    original_close = oldest.aclose
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delay_close():
        started.set()
        await release.wait()
        await original_close()
        closed.set()

    async def acquire():
        async with gateway._acquire_client({"id": "replacement"}, 10):
            pytest.fail("cancelled acquisition should not yield")

    oldest.aclose = delay_close
    task = asyncio.create_task(acquire())
    try:
        await asyncio.wait_for(started.wait(), 2)
        replacement = pool[("id:replacement", "")]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert replacement.in_use == 0
    finally:
        release.set()
        await gateway.aclose()
    await asyncio.wait_for(closed.wait(), 2)
    assert oldest.is_closed and replacement.client.is_closed


def test_archive_uses_single_snapshot_during_inserts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import zipfile
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    engine = app.state.orchestrator
    diagnostics = engine.diagnostics
    rid = "run_snapshot"
    app.state.store.save_agent_run(rid, title="test", provider_id="p", status="running", messages=[], events=[])
    for index in range(1000):
        trace = diagnostics.mark_started(rid, "model", step=index + 1, started_at=index + 1)
        diagnostics.finish(trace, "ok", duration_ms=1)
    original_list = diagnostics.list_traces
    assert len(original_list(rid, limit=1000)["items"]) == 500

    def insert_after_read(*args, **kwargs):
        result = original_list(*args, **kwargs)
        trace = diagnostics.mark_started(rid, "model", step=1001, started_at=1001)
        diagnostics.finish(trace, "ok", duration_ms=1)
        return result

    monkeypatch.setattr(diagnostics, "list_traces", insert_after_read)
    engine.evidence.put(rid, {"note": "test"}, tool="test")
    with TestClient(app) as client:
        response = client.get(f"/api/agent/runs/{rid}/bundle")
        assert response.headers["X-Archive-Truncated"] == "0"
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            snapshot = json.loads(archive.read("diagnostics.json"))
            assert snapshot["total"] == snapshot["exported"] == 1000
            assert {item["step"] for item in snapshot["items"]} == set(range(1, 1001))
            assert json.loads(archive.read("evidence_index.json"))["exported"] == 1


def test_secrets_file_cache_invalidates_on_write_replace_and_reset(tmp_path: Path) -> None:
    import json
    import os

    store = HostStateStore(data_dir=tmp_path)
    first = store._read_secrets()
    assert store._secrets_file_cache is not None
    # Mutating the returned dict must NEVER pollute the cached file content.
    first["settings"]["mutated_in_caller"] = True
    second = store._read_secrets()
    assert "mutated_in_caller" not in second["settings"]

    # Updating via _write_secrets refreshes cache immediately.
    second["settings"]["custom_flag"] = "v1"
    store._write_secrets(second)
    assert store._read_secrets()["settings"]["custom_flag"] == "v1"

    # External atomic replace (e.g., backup restore) changes inode/mtime and invalidates cache.
    alt = dict(second)
    alt["settings"] = {**second["settings"], "custom_flag": "v2_replaced"}
    tmp_file = store.secrets_path.with_suffix(".ext.tmp")
    tmp_file.write_text(json.dumps(alt, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp_file), str(store.secrets_path))
    assert store._read_secrets()["settings"]["custom_flag"] == "v2_replaced"

    # reset_connections clears the secrets file cache cleanly.
    store.reset_connections()
    assert store._secrets_file_cache is None
    assert store._read_secrets()["settings"]["custom_flag"] == "v2_replaced"


def test_system_status_uses_sql_counts_and_single_docker_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    store.upsert_provider(
        name="p1",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        api_key="sk-test-1234567890",
    )
    store.add_proxy_entries_bulk("http://127.0.0.1:8080")
    assert store.count_providers() == 1
    assert store.count_proxies() == 1

    health_calls = 0

    async def _fake_health(*, max_age: float = 0.0):
        nonlocal health_calls
        health_calls += 1
        return {
            "online": True,
            "gateway": "ok",
            "sandbox_reachable": True,
            "sandbox": {"status": "ok"},
        }

    def _forbid_list(*_a, **_kw):
        raise AssertionError("system_status should use SQL count_* instead of full list_*")

    monkeypatch.setattr(app.state.docker_mgr, "health", _fake_health)
    monkeypatch.setattr(store, "list_providers", _forbid_list)
    monkeypatch.setattr(store, "list_proxies", _forbid_list)

    with TestClient(app) as client:
        resp = client.get("/api/system/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["providers_count"] == 1
        assert body["proxies_count"] == 1
        assert health_calls == 1


@pytest.mark.asyncio
async def test_docker_manager_health_cache_and_singleflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from host.docker_manager import DockerSandboxManager

    store = HostStateStore(data_dir=tmp_path)
    mgr = DockerSandboxManager(store=store, gateway_url="http://127.0.0.1:19999")
    fetch_calls = 0
    gate = asyncio.Event()

    async def _slow_fetch():
        nonlocal fetch_calls
        fetch_calls += 1
        await gate.wait()
        res = {"online": True, "seq": fetch_calls}
        mgr._health_cache = (asyncio.get_running_loop().time(), res)
        return res

    monkeypatch.setattr(mgr, "_fetch_health_uncached", _slow_fetch)
    t1 = asyncio.create_task(mgr.health(max_age=2.0))
    t2 = asyncio.create_task(mgr.health(max_age=2.0))
    await asyncio.sleep(0.01)
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert fetch_calls == 1
    assert r1["seq"] == 1 and r2["seq"] == 1
    # Cached hit within max_age avoids another RPC.
    import time as _time
    mgr._health_cache = (_time.monotonic(), r1)
    r3 = await mgr.health(max_age=2.0)
    assert fetch_calls == 1 and r3["seq"] == 1
    # Explicit fresh call (max_age=0) bypasses cache.
    r4 = await mgr.health()
    assert fetch_calls == 2 and r4["seq"] == 2


def test_schema_creates_fluency_performance_indexes(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    with store._connect() as conn:
        indexes = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
    expected = {
        "idx_agent_runs_folder",
        "idx_agent_runs_status",
        "idx_agent_runs_updated",
        "idx_agent_runs_created",
        "idx_mail_accounts_source_synced",
        "idx_mail_accounts_synced",
        "idx_approval_proposals_status_upd",
        "idx_approval_proposals_target",
        "idx_approval_proposals_run_kind_status",
        "idx_vault_entries_updated",
        "idx_research_documents_updated",
        "idx_source_scripts_updated",
        "idx_proxy_entries_status_used",
        "idx_proxy_entries_created",
    }
    assert expected.issubset(indexes)


def test_fit_context_does_not_mutate_shallow_snapshot_message(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.docker_manager import DockerSandboxManager
    from host.llm_gateway import UnifiedLLMGateway

    store = HostStateStore(data_dir=tmp_path)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=DockerSandboxManager(store=store),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )
    big_tool_msg = {"role": "tool", "tool_call_id": "tc_1", "name": "browser_snapshot", "content": "X" * 200_000}
    run = ActiveRunState(
        run_id="run_shallow_safe",
        title="t",
        provider_id="p",
        messages=[
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_1", "name": "browser_snapshot", "arguments": "{}"}]},
            big_tool_msg,
            {"role": "user", "content": "next"},
            {"role": "assistant", "content": "done"},
        ],
    )
    snap_before = list(run.messages)
    orch._fit_context(run, model="gpt-4o", explicit_window=4096, emit_notice=False)
    # `_fit_context` replaces the compacted dict instead of mutating it in-place.
    assert snap_before[2]["content"] == "X" * 200_000
    assert run.messages[2] is not snap_before[2]
    assert len(run.messages[2]["content"]) < 200_000


@pytest.mark.asyncio
async def test_preview_capture_passes_max_side_and_sandbox_route_forwards_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.docker_manager import DockerSandboxManager
    from host.llm_gateway import UnifiedLLMGateway

    server_src = (Path(__file__).resolve().parents[1] / "sandbox" / "server.py").read_text(encoding="utf-8")
    assert "max_side: int = 1600" in server_src
    assert "max_side=safe_max_side" in server_src

    store = HostStateStore(data_dir=tmp_path)
    docker_mgr = DockerSandboxManager(store=store)
    seen_params: list[dict] = []

    async def _fake_rpc(method: str, subpath: str, *, params=None, **_kw):
        if subpath == "browser/screenshot":
            seen_params.append(dict(params or {}))
            return {
                "image_b64": base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii"),
                "url": "https://example.com",
                "title": "Example",
            }
        return {"ok": True}

    monkeypatch.setattr(docker_mgr, "sandbox_rpc", _fake_rpc)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )
    run = ActiveRunState(run_id="run_preview_ms", title="t", provider_id="p")
    await orch._capture_browser_preview(run, "run_preview_ms::default", "default", action="open")
    assert seen_params and seen_params[0].get("max_side") == 960
    assert seen_params[0].get("quality") == 62


def test_sqlite_wal_auto_detection_virtiofs_fallback_and_backup_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify WAL mode on native filesystems, safe TRUNCATE fallback on VirtioFS/network mounts,
    explicit env override, and WAL checkpoint + portable backup/restore roundtrip."""
    import sqlite3
    from host.backup_manager import _sqlite_copy_db, export_encrypted_backup, import_encrypted_backup

    # 1. Mountinfo parsing detects VirtioFS (`fakeowner`, `virtiofs`, `fuse.grpcfuse`) vs native `ext4`
    fake_mi = tmp_path / "mountinfo"
    fake_mi.write_text(
        "29 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
        "263 29 0:46 /host/data /app/data rw,nosuid,nodev - fakeowner /run/host_mark/Users rw,fakeowner\n"
        "264 29 0:47 /host/nfs /mnt/nfs rw - nfs4 10.0.0.1:/export rw\n",
        encoding="utf-8",
    )
    assert HostStateStore._is_wal_safe_filesystem(Path("/app/data/host_state.db"), mountinfo_path=fake_mi) == (
        False,
        "fakeowner",
    )
    assert HostStateStore._is_wal_safe_filesystem(Path("/mnt/nfs/host_state.db"), mountinfo_path=fake_mi) == (
        False,
        "nfs4",
    )
    assert HostStateStore._is_wal_safe_filesystem(Path("/var/lib/jinghong/host_state.db"), mountinfo_path=fake_mi) == (
        True,
        "ext4",
    )

    # 2. On native host filesystem, auto mode enables WAL and exposes journal_mode in get_db_metrics()
    monkeypatch.delenv("JINGHONG_SQLITE_JOURNAL_MODE", raising=False)
    store = HostStateStore(data_dir=tmp_path / "native_data")
    assert store.get_db_metrics()["journal_mode"] == "wal"
    with store._connect() as conn:
        assert str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"

    # 3. Simulated unsafe VirtioFS mount falls back to TRUNCATE (no -shm mmap)
    virtio_db = tmp_path / "virtio.db"
    virtio_db.touch()
    fake_virtio_mi = tmp_path / "mountinfo_virtio"
    fake_virtio_mi.write_text(
        f"10 1 0:46 / / rw - ext4 /dev/sda1 rw\n"
        f"20 10 0:47 / {tmp_path.resolve()} rw - fakeowner /run/host_mark rw\n",
        encoding="utf-8",
    )
    assert HostStateStore._configure_sqlite_journal(virtio_db, mountinfo_path=fake_virtio_mi) == "truncate"

    # 4. Explicit env override `delete` is honored
    monkeypatch.setenv("JINGHONG_SQLITE_JOURNAL_MODE", "delete")
    assert HostStateStore._configure_sqlite_journal(virtio_db) == "delete"
    monkeypatch.delenv("JINGHONG_SQLITE_JOURNAL_MODE", raising=False)

    # 5. Checkpoint + backup export yields portable DELETE snapshot, and restore re-enables WAL cleanly
    store.log_audit("system", "wal_test_marker", {"ok": True})
    copied_db = tmp_path / "copied.db"
    _sqlite_copy_db(store.db_path, copied_db)
    c_conn = sqlite3.connect(str(copied_db))
    try:
        assert str(c_conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "delete"
    finally:
        c_conn.close()

    exported = export_encrypted_backup(store, password="WalBackupPassword#2027")
    res = import_encrypted_backup(store, bundle=exported["bundle"], password="WalBackupPassword#2027", mode="replace")
    assert res["ok"] is True
    assert store.get_db_metrics()["journal_mode"] == "wal"
    with store._connect() as conn:
        assert str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"


def test_context_breakdown_computation_and_usage_broadcast(tmp_path: Path) -> None:
    """Verify `_compute_context_breakdown` splits system/skills/history/tools tokens and flows via `_accumulate_usage`."""
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.docker_manager import DockerSandboxManager
    from host.llm_gateway import UnifiedLLMGateway

    emitted: list[dict] = []
    store = HostStateStore(data_dir=tmp_path / "data")
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=DockerSandboxManager(store=store),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda ev, data: emitted.append({"ev": ev, "data": data}),
    )
    run = ActiveRunState(
        run_id="run_ctx_bd_1",
        title="ctx",
        provider_id="p1",
        skill_context="Detailed skill instructions " * 40,
        evidence_context="Retained HAR evidence digest " * 30,
        messages=[
            {"role": "user", "content": "Analyze this endpoint " * 20},
            {"role": "assistant", "content": "Calling tool now", "tool_calls": [{"id": "c1", "name": "http", "arguments": "{}"}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"body": "' + ("x" * 1200) + '"}'},
        ],
    )
    orch._accumulate_usage(
        run,
        {"prompt_tokens": 5000, "completion_tokens": 200, "cached_tokens": 1000},
        step=1,
        provider={"model": "gpt-4o", "context_window": 128000},
    )
    bd = run.usage_totals.get("context_breakdown")
    assert isinstance(bd, dict)
    assert bd["system_tokens"] > 0
    assert bd["skills_tokens"] > 0
    assert bd["history_tokens"] > 0
    assert bd["tools_tokens"] > 0
    assert bd["total_tokens"] == (
        bd["system_tokens"] + bd["skills_tokens"] + bd["history_tokens"] + bd["tools_tokens"]
    )
    usage_events = [e["data"] for e in emitted if e["ev"] == "agent_event" and e["data"].get("kind") == "usage"]
    assert usage_events and usage_events[-1]["totals"]["context_breakdown"] == bd

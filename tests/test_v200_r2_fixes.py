"""Codex Round 2 regression tests: atomic run startup policy rollback (P1-01) and batch attachment binding (P2-01)."""

from __future__ import annotations

import copy
from unittest.mock import AsyncMock

import httpx
import pytest

from host.app import create_workbench_app
from host.llm_gateway import NormalizedLLMResponse


@pytest.fixture
def r2_workbench(tmp_path, monkeypatch):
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
    monkeypatch.setattr(
        engine.docker_mgr,
        "sandbox_rpc",
        AsyncMock(return_value={"ok": True}),
    )
    yield app, engine, store
    store.reset_connections()


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/",
        headers={"X-Requested-With": "jinghong"},
    )


@pytest.mark.asyncio
async def test_p1_01_failed_startup_never_escalates_readonly_policy_on_settings_or_mid_try_error(
    r2_workbench, monkeypatch
):
    app, engine, store = r2_workbench
    doc = store.create_document(site="example.com", title="Notes", body_md="hello")

    async with _client(app) as client:
        # 1. Run completes under strict readonly policy.
        r1 = await client.post(
            "agent/start",
            json={
                "prompt": "Inspect site safely",
                "task_options": {"policy": "readonly"},
                "max_steps": 2,
            },
        )
        assert r1.status_code == 200, r1.text
        rid = r1.json()["run_id"]
        run = engine.active_runs[rid]
        await run.task
        assert run.policy == "readonly"
        assert run.usage_totals["task_policy"]["policy"] == "readonly"

        snap_permissions = list(run.permissions)
        snap_exec_id = run.execution_id
        snap_rules = copy.deepcopy(run.validation_rules)
        snap_skill = run.skill_context
        snap_effort = run.reasoning_effort
        snap_picks = copy.deepcopy(run.reference_picks)
        snap_msgs = len(run.messages)

        # 2. Fault-inject get_settings() during a follow-up requesting elevated standard policy.
        orig_get_settings = store.get_settings

        def boom_settings():
            raise RuntimeError("settings database busy")

        monkeypatch.setattr(store, "get_settings", boom_settings)
        r_fail_settings = await client.post(
            "agent/start",
            json={
                "run_id": rid,
                "prompt": "Try elevated standard mode",
                "reasoning_effort": "high",
                "task_options": {"policy": "standard"},
                "reference_targets": [{"kind": "doc", "id": doc["id"]}],
            },
        )
        assert r_fail_settings.status_code == 400
        monkeypatch.setattr(store, "get_settings", orig_get_settings)

        # Verify zero policy/permission/context leakage in memory or DB.
        assert run.policy == "readonly"
        assert run.permissions == snap_permissions
        assert run.usage_totals["task_policy"]["policy"] == "readonly"
        assert run.execution_id == snap_exec_id
        assert run.validation_rules == snap_rules
        assert run.skill_context == snap_skill
        assert run.reasoning_effort == snap_effort
        assert run.reference_picks == snap_picks
        assert len(run.messages) == snap_msgs
        db_row = store.get_agent_run(rid, include_messages=True)
        assert db_row["usage"]["task_policy"]["policy"] == "readonly"

        # 3. Fault-inject inside the try-block AFTER policy/permissions/reference_picks were mutated.
        orig_record_event = engine._record_event

        def boom_on_user_msg(r_obj, kind, payload):
            if kind == "user_message":
                raise RuntimeError("synthetic event store failure")
            return orig_record_event(r_obj, kind, payload)

        monkeypatch.setattr(engine, "_record_event", boom_on_user_msg)
        r_fail_mid = await client.post(
            "agent/start",
            json={
                "run_id": rid,
                "prompt": "Try mid-startup failure under standard",
                "reasoning_effort": "high",
                "task_options": {"policy": "standard"},
                "reference_targets": [{"kind": "doc", "id": doc["id"]}],
            },
        )
        assert r_fail_mid.status_code == 400
        monkeypatch.setattr(engine, "_record_event", orig_record_event)

        assert run.policy == "readonly"
        assert run.permissions == snap_permissions
        assert run.usage_totals["task_policy"]["policy"] == "readonly"
        assert run.execution_id == snap_exec_id
        assert run.validation_rules == snap_rules
        assert run.skill_context == snap_skill
        assert run.reasoning_effort == snap_effort
        assert run.reference_picks == snap_picks
        assert len(run.messages) == snap_msgs

        # 4. Subsequent normal send with no explicit policy MUST inherit readonly!
        r_next = await client.post(
            "agent/start",
            json={"run_id": rid, "prompt": "Continue with inherited policy", "max_steps": 2},
        )
        assert r_next.status_code == 200, r_next.text
        await run.task
        assert run.policy == "readonly"
        assert run.permissions == snap_permissions
        assert run.usage_totals["task_policy"]["policy"] == "readonly"


@pytest.mark.asyncio
async def test_r3_p1_01_deferred_event_persistence_prevents_db_policy_leak_after_eviction(
    r2_workbench, monkeypatch
):
    app, engine, store = r2_workbench
    doc = store.create_document(site="example.com", title="Audit Doc", body_md="sensitive notes")

    async with _client(app) as client:
        r1 = await client.post(
            "agent/start",
            json={
                "prompt": "Readonly inspection",
                "task_options": {"policy": "readonly"},
                "max_steps": 2,
            },
        )
        assert r1.status_code == 200, r1.text
        rid = r1.json()["run_id"]
        run = engine.active_runs[rid]
        await run.task
        assert (await engine._flush_persist(run))[0]
        assert run.status == "completed"
        assert run.policy == "readonly"

        # Simulate persistence debounce window elapsed so an unguarded `reference_picked`
        # event would trigger an async SQLite write.
        run.last_persisted_at = 0.0
        leaked_broadcasts: list[dict] = []
        orig_broadcast = engine._broadcast

        def spy_broadcast(ev_type, data):
            if ev_type == "agent_event" and isinstance(data, dict) and data.get("run_id") == rid:
                leaked_broadcasts.append(dict(data))
            return orig_broadcast(ev_type, data)

        orig_record = engine._record_event

        def fail_user_message(r_obj, kind, payload):
            if kind == "user_message":
                raise RuntimeError("boom on user_message after reference_picked")
            return orig_record(r_obj, kind, payload)

        monkeypatch.setattr(engine, "_broadcast", spy_broadcast)
        monkeypatch.setattr(engine, "_record_event", fail_user_message)

        r_fail = await client.post(
            "agent/start",
            json={
                "run_id": rid,
                "prompt": "Attempt escalated turn with valid doc reference",
                "task_options": {"policy": "standard"},
                "reference_targets": [{"kind": "doc", "id": doc["id"]}],
            },
        )
        assert r_fail.status_code == 400
        monkeypatch.setattr(engine, "_record_event", orig_record)
        monkeypatch.setattr(engine, "_broadcast", orig_broadcast)

        # Wait for any background persistence threads to drain.
        await engine._flush_persist(run)

        assert leaked_broadcasts == [], f"Uncommitted events leaked over WS: {leaked_broadcasts}"
        assert run.status == "completed"
        assert run.policy == "readonly"
        assert run.usage_totals["task_policy"]["policy"] == "readonly"

        # Verify SQLite was NOT polluted with running/standard/reference_picked!
        db_row = store.get_agent_run(rid, include_messages=True)
        assert db_row is not None
        assert db_row["status"] == "completed"
        assert db_row["usage"]["task_policy"]["policy"] == "readonly"
        assert all(ev.get("kind") != "reference_picked" for ev in (db_row.get("events") or []))

        # Simulate memory eviction and reload from SQLite -> continuation MUST still inherit readonly!
        engine.active_runs.clear()
        r_cont = await client.post(
            "agent/start",
            json={"run_id": rid, "prompt": "Resume after eviction", "max_steps": 2},
        )
        assert r_cont.status_code == 200, r_cont.text
        reloaded_run = engine.active_runs[rid]
        await reloaded_run.task
        assert reloaded_run.policy == "readonly"
        assert reloaded_run.usage_totals["task_policy"]["policy"] == "readonly"


@pytest.mark.asyncio
async def test_p2_01_batch_attachment_validation_and_rollback_allows_retry_on_new_run(
    r2_workbench, monkeypatch
):
    from host.chat_uploads import (
        bind_and_prepare_chat_attachments,
        load_chat_upload,
        save_chat_upload,
    )
    import host.chat_uploads as chat_uploads_mod

    app, engine, store = r2_workbench
    up_a = save_chat_upload(
        store.sandbox_root,
        b"valid content A",
        filename="report.txt",
        content_type_hint="text/plain",
    )
    up_b = save_chat_upload(
        store.sandbox_root,
        b"valid content B",
        filename="second.txt",
        content_type_hint="text/plain",
    )

    # 1. Valid A + missing B via real HTTP /api/agent/start -> HTTP 400 and A stays unbound!
    async with _client(app) as client:
        r_bad = await client.post(
            "agent/start",
            json={
                "prompt": "Analyze both",
                "attachment_ids": [up_a["id"], "up_0000000000000000"],
            },
        )
        assert r_bad.status_code == 400
        loaded_a = load_chat_upload(store.sandbox_root, up_a["id"])
        assert loaded_a is not None
        assert not loaded_a[0].get("bound_run_id")

        # 2. Simulate partial write failure while binding A then B -> A must roll back to unbound!
        orig_write = chat_uploads_mod._write_upload_meta_atomic
        calls = {"n": 0}

        def fail_second_write(meta_dir, meta):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full on second attachment")
            return orig_write(meta_dir, meta)

        monkeypatch.setattr(chat_uploads_mod, "_write_upload_meta_atomic", fail_second_write)
        with pytest.raises(OSError, match="disk full"):
            bind_and_prepare_chat_attachments(
                store.sandbox_root,
                [up_a["id"], up_b["id"]],
                run_id="run_failwrite01",
            )
        monkeypatch.setattr(chat_uploads_mod, "_write_upload_meta_atomic", orig_write)
        assert not load_chat_upload(store.sandbox_root, up_a["id"])[0].get("bound_run_id")
        assert not load_chat_upload(store.sandbox_root, up_b["id"])[0].get("bound_run_id")

        # 3. Simulate failure AFTER binding attachments inside start_or_continue_run -> A must roll back!
        orig_record = engine._record_event

        def boom_record(run_obj, kind, payload):
            if kind == "user_message":
                raise RuntimeError("startup crashed after bind")
            return orig_record(run_obj, kind, payload)

        monkeypatch.setattr(engine, "_record_event", boom_record)
        r_crash = await client.post(
            "agent/start",
            json={"prompt": "Will crash mid-start", "attachment_ids": [up_a["id"]]},
        )
        assert r_crash.status_code == 400
        monkeypatch.setattr(engine, "_record_event", orig_record)
        assert not load_chat_upload(store.sandbox_root, up_a["id"])[0].get("bound_run_id")

        # 4. Retry on a fresh new run with only valid attachment A -> succeeds cleanly!
        r_retry = await client.post(
            "agent/start",
            json={"prompt": "Retry with valid attachment", "attachment_ids": [up_a["id"]], "max_steps": 2},
        )
        assert r_retry.status_code == 200, r_retry.text
        new_rid = r_retry.json()["run_id"]
        await engine.active_runs[new_rid].task
        assert load_chat_upload(store.sandbox_root, up_a["id"])[0].get("bound_run_id") == new_rid


@pytest.mark.asyncio
async def test_r4_p2_01_long_session_600_event_boundary_startup_rollback_and_replay(
    r2_workbench, monkeypatch
):
    """Round 4 P2-01: When an existing run already has 600 events and a failed startup records
    `reference_picked` (601st event), rollback must restore all 600 original events with zero
    uncommitted events left behind and zero duplicate event_seq on subsequent successful turns."""
    app, engine, store = r2_workbench
    doc = store.create_document(site="example.com", title="Long Session Ref", body_md="reference body")

    async with _client(app) as client:
        r1 = await client.post(
            "agent/start",
            json={
                "prompt": "Initial turn",
                "task_options": {"policy": "standard"},
            },
        )
        assert r1.status_code == 200
        rid = r1.json()["run_id"]
        run = engine.active_runs[rid]
        await run.task
        await engine._flush_persist(run)

        # Populate exactly 600 historical events (event_seq 1..600) and cache entries
        base_ts = 1_700_000_000.0
        run.events[:] = [
            {"ts": base_ts + i, "run_id": rid, "kind": "step", "step": i, "event_seq": i}
            for i in range(1, 601)
        ]
        run.event_seq = 600
        run.ev_persist_json_cache[600] = '{"event_seq":600}'
        engine._persist_run(run)
        await engine._flush_persist(run)

        # Trigger startup with a valid reference (records 601st event `reference_picked`), then fail at `user_message`
        orig_record_event = engine._record_event
        recorded_before_fail: list[tuple[str, int]] = []

        def _fail_on_user_message(r, kind, payload, *args, **kwargs):
            if kind == "user_message":
                raise RuntimeError("injected failure at user_message")
            ev = orig_record_event(r, kind, payload, *args, **kwargs)
            if ev is not None:
                recorded_before_fail.append((kind, int(ev["event_seq"])))
            return ev

        monkeypatch.setattr(engine, "_record_event", _fail_on_user_message)
        r_fail = await client.post(
            "agent/start",
            json={
                "run_id": rid,
                "prompt": "Should fail after 601st event",
                "reference_targets": [{"id": doc["id"], "kind": "doc"}],
            },
        )
        assert r_fail.status_code == 400
        assert recorded_before_fail == [("reference_picked", 601)]
        monkeypatch.setattr(engine, "_record_event", orig_record_event)
        await engine._flush_persist(run)

        # All 600 original events must be restored intact, with NO uncommitted reference_picked or trim loss!
        assert len(run.events) == 600
        assert run.event_seq == 600
        assert run.events[0]["event_seq"] == 1
        assert run.events[-1]["event_seq"] == 600
        assert not any(ev.get("kind") == "reference_picked" for ev in run.events)
        assert 600 in run.ev_persist_json_cache
        assert not any(k > 600 for k in run.ev_persist_json_cache)

        # Now execute a successful follow-up with the same doc reference and verify unique monotonic sequences
        r_ok = await client.post(
            "agent/start",
            json={
                "run_id": rid,
                "prompt": "Follow-up succeeds cleanly",
                "reference_targets": [{"id": doc["id"], "kind": "doc"}],
            },
        )
        assert r_ok.status_code == 200
        await run.task
        await engine._flush_persist(run)

        # Committed trim reduced 602+ events cleanly to 400 in RAM; no duplicate event_seq in RAM or SQLite!
        ram_seqs = [ev["event_seq"] for ev in run.events]
        assert len(ram_seqs) == len(set(ram_seqs)), f"Duplicate event_seq in RAM: {ram_seqs[-10:]}"
        assert ram_seqs == sorted(ram_seqs)
        assert sum(1 for ev in run.events if ev.get("kind") == "reference_picked") == 1

        saved_after = store.get_agent_run(rid)
        assert saved_after is not None
        db_seqs = [ev["event_seq"] for ev in saved_after["events"]]
        assert len(db_seqs) == len(set(db_seqs)), f"Duplicate event_seq in SQLite: {db_seqs[-10:]}"
        assert db_seqs == sorted(db_seqs)
        assert sum(1 for ev in saved_after["events"] if ev.get("kind") == "reference_picked") == 1


@pytest.mark.asyncio
async def test_r5_p1_02_deleting_run_while_waiting_on_reclaim_lease_returns_404_and_never_resurrects(
    r2_workbench,
):
    """Round 5 P1-02: if an existing session is deleted while a continuation request (or fork) is
    waiting for an artifact reclaim lease, releasing the lease MUST reject with 404 and MUST NEVER
    resurrect the deleted conversation or its message history in SQLite or active_runs."""
    import asyncio

    app, engine, store = r2_workbench
    async with _client(app) as client:
        # 1. Create a completed session with historical messages and evict from active_runs
        #    so continuation exercises the SQLite `stored` reload path (Codex exact repro).
        r1 = await client.post(
            "agent/start",
            json={
                "prompt": "Secret historical turn that must stay deleted",
                "task_options": {"policy": "readonly"},
            },
        )
        assert r1.status_code == 200
        rid = r1.json()["run_id"]
        run = engine.active_runs[rid]
        await run.task
        await engine._flush_persist(run)
        engine.active_runs.pop(rid, None)

        saved_before = store.get_agent_run(rid, include_messages=True)
        assert saved_before is not None
        assert any("Secret historical turn" in str(m.get("content") or "") for m in saved_before["messages"])

        # 2. Acquire an artifact reclaim lease on this run's scope (simulating in-flight Phase 2 commit)
        approved, skipped, acquired = engine.try_acquire_artifact_reclaim_leases([rid])
        assert approved == [rid] and skipped == []

        # 3. Start continuation & fork requests — both block waiting on the reclaim lease
        cont_task = asyncio.create_task(
            client.post(
                "agent/start",
                json={"run_id": rid, "prompt": "Continue after lease"},
            )
        )
        fork_task = asyncio.create_task(
            client.post(
                f"agent/runs/{rid}/fork",
                json={"round_index": 1},
            )
        )
        await asyncio.sleep(0.05)
        assert not cont_task.done(), "Continuation must still be waiting on reclaim lease"

        # 4. Delete the session via real API while continuation is waiting
        r_del = await client.delete(f"agent/runs/{rid}")
        assert r_del.status_code == 200
        assert store.get_agent_run(rid) is None

        # 5. Release the reclaim lease and verify neither continuation nor fork resurrects the deleted run!
        engine.release_artifact_reclaim_leases(acquired)
        r_cont = await asyncio.wait_for(cont_task, timeout=5.0)
        r_fork = await asyncio.wait_for(fork_task, timeout=5.0)

        assert r_cont.status_code == 404, f"Expected 404 after deletion during wait, got {r_cont.status_code}: {r_cont.text}"
        assert r_fork.status_code == 404, f"Expected 404 on fork after deletion during wait, got {r_fork.status_code}: {r_fork.text}"
        assert store.get_agent_run(rid) is None, "Deleted run MUST NOT reappear in SQLite!"
        assert rid not in engine.active_runs, "Deleted run MUST NOT reappear in active_runs!"

        # 6. Verify a fresh brand-new client-specified run ID (never previously existing) still works normally!
        r_new = await client.post(
            "agent/start",
            json={"run_id": "run_fresh1234", "prompt": "Brand new explicit run"},
        )
        assert r_new.status_code == 200
        assert r_new.json()["run_id"] == "run_fresh1234"
        await engine.active_runs["run_fresh1234"].task


@pytest.mark.asyncio
async def test_r6_p1_02_concurrent_deletes_serialized_and_cannot_wipe_recreated_same_id_run(
    r2_workbench, monkeypatch
):
    """Round 6 P1-02: two concurrent DELETE requests on the same `run_id` MUST be serialized via
    per-run lock + refcounted deleting state; while deletion is in flight, recreating the same ID
    returns 409; after both deletes finish cleanly, recreating the same ID persists intact in both
    RAM and SQLite; and a stale delete with an older create generation can never touch a newer incarnation."""
    import asyncio

    app, engine, store = r2_workbench
    rid = "run_recreate99"

    async with _client(app) as client:
        # 1. Create initial run with explicit ID and flush to SQLite
        r1 = await client.post("agent/start", json={"run_id": rid, "prompt": "Incarnation 1"})
        assert r1.status_code == 200
        await engine.active_runs[rid].task
        await engine._flush_persist(engine.active_runs[rid])

        # 2. Pause DELETE #1 mid-flight during `browser/close` RPC
        close_entered = asyncio.Event()
        close_release = asyncio.Event()
        purge_calls: list[str] = []

        async def _gated_rpc(method: str, path: str, *, json_body=None, timeout=10.0):
            if path == "browser/close" and not close_entered.is_set():
                close_entered.set()
                await close_release.wait()
                return {"closed_sessions": []}
            if path == "fs/purge_task":
                purge_calls.append(str((json_body or {}).get("session_id") or ""))
            return {"ok": True}

        monkeypatch.setattr(engine.docker_mgr, "sandbox_rpc", _gated_rpc)

        del1_task = asyncio.create_task(client.delete(f"agent/runs/{rid}"))
        await asyncio.wait_for(close_entered.wait(), timeout=5.0)

        # 3. Fire DELETE #2 concurrently while DELETE #1 is paused -> DELETE #2 MUST wait on lock (not finish early!)
        del2_task = asyncio.create_task(client.delete(f"agent/runs/{rid}"))
        await asyncio.sleep(0.05)
        assert not del2_task.done(), "DELETE #2 must serialize behind DELETE #1 instead of finishing early!"

        # 4. Attempting to recreate `rid` while DELETE #1/#2 are still in flight MUST fail with 409!
        r_mid = await client.post("agent/start", json={"run_id": rid, "prompt": "Too early recreate"})
        assert r_mid.status_code == 409

        # 5. Unblock DELETE #1 -> DELETE #1 completes (200), DELETE #2 sees already deleted (404), only 1 purge!
        close_release.set()
        r_del1 = await asyncio.wait_for(del1_task, timeout=5.0)
        r_del2 = await asyncio.wait_for(del2_task, timeout=5.0)
        assert r_del1.status_code == 200
        assert r_del2.status_code == 404
        assert purge_calls == [rid], f"Expected single fs/purge_task for DELETE #1 only, got {purge_calls}"
        assert store.get_agent_run(rid) is None

        # 6. Now recreate a brand-new session with the exact same `run_id` -> succeeds & stays intact in SQLite!
        r_recreate = await client.post("agent/start", json={"run_id": rid, "prompt": "Incarnation 2 fresh"})
        assert r_recreate.status_code == 200
        new_run = engine.active_runs[rid]
        await new_run.task
        await engine._flush_persist(new_run)
        saved_inc2 = store.get_agent_run(rid, include_messages=True)
        assert saved_inc2 is not None
        assert any("Incarnation 2 fresh" in str(m.get("content") or "") for m in saved_inc2["messages"])

        # 7. Verify direct stale-generation guard: a stale `_delete_run_inner` with older `expected_create_gen`
        #    cannot delete the newer incarnation's SQLite row or call `fs/purge_task`.
        stale_gen = engine._run_create_gen[rid] - 1
        purge_calls.clear()
        stale_ok = await engine._delete_run_inner(rid, expected_create_gen=stale_gen)
        assert stale_ok is False
        assert purge_calls == []
        assert store.get_agent_run(rid) is not None
        assert rid in engine.active_runs

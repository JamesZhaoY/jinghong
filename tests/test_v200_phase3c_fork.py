"""Phase 3C (B5) regression tests for Fork-from-Turn, lineage persistence, and source-file references."""

from __future__ import annotations

import os
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest

from host.app import create_workbench_app
from host.llm_gateway import NormalizedLLMResponse
from host.run_history import ForkConflictError, slice_run_for_fork


@pytest.fixture
def fork_workbench(tmp_path, monkeypatch):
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
        AsyncMock(return_value=NormalizedLLMResponse(content="Follow-up reply.", tool_calls=[])),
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


def test_slice_run_for_fork_validates_tool_pairing_and_event_truncation():
    # 3 rounds with parallel tool calls in round 2; events truncated to only round 3!
    messages = [
        {"role": "user", "content": "Round 1 prompt", "ts": 10},
        {"role": "assistant", "content": "Round 1 answer", "ts": 11},
        {"role": "user", "content": "Round 2 prompt", "ts": 20},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_a", "name": "sandbox_fs", "arguments": "{}"},
                {"id": "call_b", "name": "sandbox_fs", "arguments": "{}"},
            ],
            "ts": 21,
        },
        {"role": "tool", "tool_call_id": "call_b", "content": '{"ok": true}'},
        {"role": "tool", "tool_call_id": "call_a", "content": '{"ok": true}'},
        {"role": "assistant", "content": "Round 2 answer", "ts": 22},
        {"role": "user", "content": "Round 3 prompt", "ts": 30},
        {"role": "assistant", "content": "Round 3 answer", "ts": 31},
    ]
    truncated_events = [
        {"kind": "user_message", "content": "Round 3 prompt", "ts": 30, "event_seq": 301},
        {"kind": "assistant_message", "content": "Round 3 answer", "ts": 31, "event_seq": 302},
    ]

    f_msgs, f_evs, meta = slice_run_for_fork(messages, truncated_events, round_index=2)
    assert meta["round_index"] == 2
    assert meta["total_rounds"] == 3
    assert len(f_msgs) == 7
    assert f_msgs[-1]["content"] == "Round 2 answer"
    # Round 3 events must NOT leak into a Round 2 fork
    assert f_evs == []

    # Missing tool result -> ForkConflictError
    broken_missing = list(messages[:5]) + [{"role": "assistant", "content": "oops"}]
    with pytest.raises(ForkConflictError):
        slice_run_for_fork(broken_missing, [], round_index=2)

    # Orphan tool message -> ForkConflictError
    broken_orphan = [
        {"role": "user", "content": "R1"},
        {"role": "tool", "tool_call_id": "call_ghost", "content": "{}"},
        {"role": "assistant", "content": "done"},
    ]
    with pytest.raises(ForkConflictError):
        slice_run_for_fork(broken_orphan, [], round_index=1)

    # Active open last round -> ForkConflictError, while earlier completed round succeeds
    with pytest.raises(ForkConflictError):
        slice_run_for_fork(messages, truncated_events, round_index=3, is_active_turn_open=True)
    ok_earlier, _, _ = slice_run_for_fork(messages, truncated_events, round_index=2, is_active_turn_open=True)
    assert len(ok_earlier) == 7


@pytest.mark.asyncio
async def test_fork_isolation_lineage_persistence_and_restart_survival(fork_workbench):
    app, engine, store = fork_workbench
    src_id = "run_source_01"
    store.save_agent_run(
        src_id,
        title="原始采集任务",
        provider_id=store.list_providers()[0]["id"],
        status="completed",
        messages=[
            {"role": "user", "content": "第一轮问题", "ts": 100},
            {"role": "assistant", "content": "第一轮回答", "ts": 101},
            {"role": "user", "content": "第二轮问题", "ts": 200},
            {"role": "assistant", "content": "第二轮回答", "ts": 201},
        ],
        events=[
            {"kind": "user_message", "content": "第一轮问题", "ts": 100, "event_seq": 1},
            {"kind": "assistant_message", "content": "第一轮回答", "ts": 101, "event_seq": 2},
            {"kind": "waiting_for_human", "reason": "stale gate", "ts": 102, "event_seq": 3},
            {"kind": "user_message", "content": "第二轮问题", "ts": 200, "event_seq": 4},
            {"kind": "assistant_message", "content": "第二轮回答", "ts": 201, "event_seq": 5},
        ],
        usage={
            "prompt_tokens": 5000,
            "completion_tokens": 1200,
            "estimated_cost_usd": 0.42,
            "task_policy": {"policy": "standard", "permissions": [], "browser_engine": "chrome", "chrome_os": "linux"},
        },
        checkpoint={"label": "old-cp", "next_action": "should-be-cleared"},
        workflow_plan={"goal": "old-plan", "steps": [{"id": "s1", "title": "x", "status": "in_progress"}]},
        compaction={"summary": "old compaction summary"},
    )

    async with _client(app) as client:
        # Fork from round 1
        r_fork = await client.post(f"agent/runs/{src_id}/fork", json={"round_index": 1})
        assert r_fork.status_code == 200, r_fork.text
        fork_run = r_fork.json()["run"]
        new_id = fork_run["id"]
        assert new_id != src_id
        assert fork_run["status"] == "stopped"
        assert fork_run["forked_from"]["run_id"] == src_id
        assert fork_run["forked_from"]["round_index"] == 1

        # Verify isolated persisted state (no old checkpoint/plan/compaction/waiting events)
        saved_fork = store.get_agent_run(new_id, include_messages=True)
        assert len(saved_fork["messages"]) == 2
        assert saved_fork["checkpoint"] == {}
        assert saved_fork["workflow_plan"] == {}
        assert saved_fork["compaction"] == {}
        assert saved_fork["usage"]["prompt_tokens"] == 0
        assert saved_fork["usage"]["forked_from"]["run_id"] == src_id
        assert all(ev.get("kind") != "waiting_for_human" for ev in saved_fork["events"])

        # First follow-up turn on forked run MUST preserve `forked_from`!
        r_cont = await client.post(
            "agent/start",
            json={"run_id": new_id, "prompt": "在新分支继续分析", "max_steps": 2},
        )
        assert r_cont.status_code == 200, r_cont.text
        active_fork = engine.active_runs[new_id]
        await active_fork.task
        assert (await engine._flush_persist(active_fork))[0]
        assert active_fork.usage_totals["forked_from"]["run_id"] == src_id

        # Simulate server restart (evict active_runs) and re-fetch via HTTP
        engine.active_runs.clear()
        r_get = await client.get(f"agent/runs/{new_id}")
        assert r_get.status_code == 200, r_get.text
        got = r_get.json()
        assert got["usage"]["forked_from"]["run_id"] == src_id
        assert got["usage"]["forked_from"]["round_index"] == 1
        assert got["usage"]["forked_from"]["source_exists"] is True


@pytest.mark.asyncio
async def test_fork_source_file_reference_security_and_deleted_source_handling(fork_workbench):
    app, engine, store = fork_workbench
    src_id = "run_src_files"
    other_id = "run_other_secret"

    secret_val = "sk-fork-" + secrets.token_hex(12)
    store.create_vault_entry(
        site="fork.test",
        kind="api_key",
        label="fork-key",
        account="bot",
        secret=secret_val,
    )

    # Create upload bound to src_id so we can verify historical attachment invalidation when src_id is deleted
    from host.chat_uploads import bind_and_prepare_chat_attachments, save_chat_upload

    up_meta = save_chat_upload(store.sandbox_root, b"hello attachment", filename="brief.txt", content_type_hint="text/plain")
    bound_atts, _ = bind_and_prepare_chat_attachments(store.sandbox_root, [up_meta["id"]], run_id=src_id)

    # Create source task sandbox files, symlink escape attempt, and sibling run file
    src_ws = store.sandbox_root / "workspace" / src_id
    src_ws.mkdir(parents=True, exist_ok=True)
    (src_ws / "report.md").write_text(f"# Report\nToken={secret_val}\nSummary=OK\n", encoding="utf-8")

    outside = store.sandbox_root.parent / "outside_host_file.txt"
    outside.write_text("TOP_SECRET_HOST", encoding="utf-8")
    os.symlink(str(outside), str(src_ws / "escape_link.txt"))

    other_ws = store.sandbox_root / "workspace" / other_id
    other_ws.mkdir(parents=True, exist_ok=True)
    (other_ws / "private.txt").write_text("OTHER_RUN_DATA", encoding="utf-8")

    store.save_agent_run(
        src_id,
        title="含产物原任务",
        provider_id=store.list_providers()[0]["id"],
        status="completed",
        messages=[
            {"role": "user", "content": "读取附件", "attachments": bound_atts, "ts": 10},
            {"role": "assistant", "content": "已生成 report.md", "ts": 11},
        ],
        events=[],
        usage={},
    )

    async with _client(app) as client:
        new_id = (await client.post(f"agent/runs/{src_id}/fork", json={"round_index": 1})).json()["run"]["id"]

        # 1) Source files listing returns only safe regular files of src_id (no symlinks, no other runs)
        r_list = await client.get(f"agent/runs/{new_id}/source-files")
        assert r_list.status_code == 200, r_list.text
        listing = r_list.json()
        assert listing["has_source"] is True
        assert listing["source_deleted"] is False
        paths = [f["path"] for f in listing["files"]]
        assert paths == [f"/sandbox/workspace/{src_id}/report.md"]

        # 2) Explicit reference to missing/symlink/sibling file MUST fail with 400 and NEVER pollute run state (P1-03)
        saved_before = store.get_agent_run(new_id, include_messages=True)
        assert saved_before["status"] == "stopped"
        orig_msg_count = len(saved_before["messages"])
        for bad_path in (
            f"/sandbox/workspace/{src_id}/missing_file.txt",
            f"/sandbox/workspace/{src_id}/escape_link.txt",
            f"/sandbox/workspace/{other_id}/private.txt",
            f"/sandbox/workspace/{src_id}/../{other_id}/private.txt",
        ):
            r_bad = await client.post(
                "agent/start",
                json={
                    "run_id": new_id,
                    "prompt": "read bad",
                    "reference_targets": [{"kind": "run_file", "id": bad_path}],
                },
            )
            assert r_bad.status_code == 400
            # Verify memory, DB status, and message count are completely unpolluted
            assert new_id not in engine.active_runs
            saved_check = store.get_agent_run(new_id, include_messages=True)
            assert saved_check["status"] == "stopped"
            assert len(saved_check["messages"]) == orig_msg_count

        # 3) Explicit reference to legitimate source file succeeds and redacts secrets
        r_ok = await client.post(
            "agent/start",
            json={
                "run_id": new_id,
                "prompt": "基于 report.md 继续",
                "reference_targets": [{"kind": "run_file", "id": f"/sandbox/workspace/{src_id}/report.md"}],
                "max_steps": 2,
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        run = engine.active_runs[new_id]
        await run.task
        assert run.status == "completed"
        wire_content = engine.llm_gw.stream_complete.await_args_list[-1].kwargs["messages"][-1]["content"]
        assert "Summary=OK" in wire_content
        assert secret_val not in wire_content

        # Also verify failing run_file on an ALREADY-in-memory completed run preserves its status & messages
        in_mem_msgs_before = len(run.messages)
        r_bad_mem = await client.post(
            "agent/start",
            json={
                "run_id": new_id,
                "prompt": "bad on in-mem run",
                "reference_targets": [{"kind": "run_file", "id": f"/sandbox/workspace/{src_id}/does_not_exist.md"}],
            },
        )
        assert r_bad_mem.status_code == 400
        assert engine.active_runs[new_id].status == "completed"
        assert len(engine.active_runs[new_id].messages) == in_mem_msgs_before

        # 4) Delete source run -> graceful degradation on GET run, GET source-files, and run_file pick
        await engine.delete_run(src_id)

        r_after = await client.get(f"agent/runs/{new_id}")
        assert r_after.status_code == 200
        after_data = r_after.json()
        assert after_data["usage"]["forked_from"]["source_exists"] is False
        first_atts = after_data["messages"][0].get("attachments") or []
        assert first_atts and first_atts[0].get("unavailable") is True

        r_list_after = await client.get(f"agent/runs/{new_id}/source-files")
        assert r_list_after.status_code == 200
        assert r_list_after.json()["source_deleted"] is True
        assert r_list_after.json()["files"] == []

        r_ref_deleted = await client.post(
            "agent/start",
            json={
                "run_id": new_id,
                "prompt": "再引用一次",
                "reference_targets": [{"kind": "run_file", "id": f"/sandbox/workspace/{src_id}/report.md"}],
            },
        )
        assert r_ref_deleted.status_code == 400
        assert "原任务已被删除" in r_ref_deleted.json()["detail"]


def test_p2_02_fork_excludes_next_round_recovery_message_and_stale_event_ids():
    messages = [
        {"role": "user", "content": "第一轮用户问题", "ts": 10},
        {"role": "assistant", "content": "第一轮助手回答", "ts": 11},
        {
            "role": "user",
            "content": '[恢复信息] 最近检查点仅代表上次确认的安全边界\n{"next_action": "do_round_2"}',
            "ts": 19,
        },
        {"role": "user", "content": "第二轮用户问题", "ts": 20},
        {"role": "assistant", "content": "第二轮助手回答", "ts": 21},
    ]
    events = [
        {
            "kind": "user_message",
            "content": "第一轮用户问题",
            "execution_id": "exec_old_1",
            "slot_id": 7,
            "session_key": "run_src::default",
            "run_id": "run_src",
            "ts": 10,
        },
        {
            "kind": "assistant_message",
            "content": "第一轮助手回答",
            "execution_id": "exec_old_1",
            "run_id": "run_src",
            "ts": 11,
        },
        {"kind": "user_message", "content": "第二轮用户问题", "ts": 20},
        {"kind": "assistant_message", "content": "第二轮助手回答", "ts": 21},
    ]
    f_msgs, f_evs, meta = slice_run_for_fork(messages, events, round_index=1)
    assert meta["round_index"] == 1
    assert len(f_msgs) == 2
    assert all("[恢复信息]" not in str(m.get("content") or "") for m in f_msgs)
    assert f_msgs[-1]["content"] == "第一轮助手回答"
    assert len(f_evs) == 2
    for ev in f_evs:
        for stale_key in ("execution_id", "slot_id", "session_key", "browser_session_key", "run_id"):
            assert stale_key not in ev


@pytest.mark.asyncio
async def test_p1_04_fork_persistence_is_atomic_on_audit_redaction_and_delete_failures(fork_workbench, monkeypatch):
    app, engine, store = fork_workbench
    src_id = "run_atomic_src"
    store.save_agent_run(
        src_id,
        title="原子事务测试原任务",
        provider_id=store.list_providers()[0]["id"],
        status="completed",
        messages=[
            {"role": "user", "content": "R1", "ts": 10},
            {"role": "assistant", "content": "A1", "ts": 11},
        ],
        events=[],
        usage={},
    )

    def _run_count() -> int:
        return len(store.list_agent_runs(archived=False)) + len(store.list_agent_runs(archived=True))

    before_count = _run_count()

    # 1) Audit insert failure MUST roll back the entire IMMEDIATE transaction (no orphan forked run!)
    orig_insert_audit = store._insert_audit_in_conn

    def _boom_audit(*args, **kwargs):
        raise RuntimeError("simulated audit disk failure")

    monkeypatch.setattr(store, "_insert_audit_in_conn", _boom_audit)
    with pytest.raises(RuntimeError, match="simulated audit disk failure"):
        await engine.fork_run(src_id, round_index=1)
    assert _run_count() == before_count
    monkeypatch.setattr(store, "_insert_audit_in_conn", orig_insert_audit)

    # 2) Redaction preparation failure MUST abort before writing any row
    orig_redact = store.require_redaction_pairs
    monkeypatch.setattr(store, "require_redaction_pairs", lambda: (_ for _ in ()).throw(RuntimeError("redaction unavailable")))
    with pytest.raises(RuntimeError, match="redaction unavailable"):
        await engine.fork_run(src_id, round_index=1)
    assert _run_count() == before_count
    monkeypatch.setattr(store, "require_redaction_pairs", orig_redact)

    # 3) Concurrent deletion of source run before IMMEDIATE transaction commits MUST fail with KeyError & zero orphan run
    orig_create_fork = store.create_forked_agent_run

    def _delete_then_create(**kwargs):
        store.delete_agent_run(src_id)
        return orig_create_fork(**kwargs)

    monkeypatch.setattr(store, "create_forked_agent_run", _delete_then_create)
    with pytest.raises(KeyError):
        await engine.fork_run(src_id, round_index=1)
    assert _run_count() == before_count - 1

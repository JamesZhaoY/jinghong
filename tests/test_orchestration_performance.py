"""Regression tests for P0/P1/P2 orchestration performance optimizations."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.evidence_store import EvidenceStore
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.tool_dag import (
    NodeState,
    ToolDagScheduler,
    build_dag,
    tool_concurrency_category,
)
from host.workflow_governor import WorkflowGovernor, compute_sandbox_artifact_fingerprint


@dataclass
class _Call:
    id: str
    name: str
    arguments: dict[str, Any]


# ---------------------------------------------------------------------------
# P0-1: Bounded DAG concurrency (global + per-category) & queue/run metrics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_1_dag_global_max_concurrency_bounds_burst_and_records_queue_wait() -> None:
    calls = [_Call(f"h{i}", "protocol_http_request", {"url": f"https://example.com/{i}", "browser_id": f"b{i}"}) for i in range(10)]
    nodes = build_dag(calls)
    active = 0
    observed_peak = 0

    async def runner(node):
        nonlocal active, observed_peak
        active += 1
        observed_peak = max(observed_peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return {"ok": True, "id": node.id}

    sched = ToolDagScheduler(nodes, runner, max_concurrency=4, category_limits={"http_read": 4})
    settled = await sched.run()

    assert len(settled) == 10
    assert all(n.state is NodeState.SUCCEEDED for n in settled)
    assert observed_peak == 4
    stats = sched.stats()
    assert stats["peak_concurrency"] == 4
    assert stats["max_concurrency"] == 4
    assert stats["max_queue_wait_ms"] > 0
    assert stats["total_run_ms"] > 0


@pytest.mark.asyncio
async def test_p0_1_dag_category_limit_does_not_starve_other_categories() -> None:
    # 5 REA nodes (category limit=2) + 4 HTTP read nodes (category limit=6), global cap=6.
    # Because category semaphore is acquired BEFORE global semaphore, saturated REA nodes
    # must NEVER hold global permits and starve HTTP read nodes.
    calls = [
        *[_Call(f"rea_{i}", "rea_analyze_js_bundle", {"input_path": f"/sandbox/artifacts/b{i}"}) for i in range(5)],
        *[_Call(f"http_{i}", "protocol_http_request", {"url": f"https://api.example/{i}", "browser_id": f"b{i}"}) for i in range(4)],
    ]
    nodes = build_dag(calls)
    assert tool_concurrency_category("rea_analyze_js_bundle") == "rea"
    assert tool_concurrency_category("protocol_http_request") == "http_read"
    assert tool_concurrency_category("sandbox_fs", {"action": "write"}) == "fs_write"
    assert tool_concurrency_category("sandbox_fs", {"action": "read"}) == "http_read"
    assert tool_concurrency_category("captcha_driver") == "vision_captcha"

    rea_active = 0
    rea_peak = 0
    http_active = 0
    http_peak = 0

    async def runner(node):
        nonlocal rea_active, rea_peak, http_active, http_peak
        if node.category == "rea":
            rea_active += 1
            rea_peak = max(rea_peak, rea_active)
            await asyncio.sleep(0.04)
            rea_active -= 1
        else:
            http_active += 1
            http_peak = max(http_peak, http_active)
            await asyncio.sleep(0.04)
            http_active -= 1
        return {"ok": True}

    sched = ToolDagScheduler(nodes, runner, max_concurrency=6)
    settled = await sched.run()

    assert all(n.state is NodeState.SUCCEEDED for n in settled)
    assert rea_peak <= 2
    assert http_peak == 4
    assert sched.stats()["peak_concurrency"] <= 6
    assert sched.stats()["peak_by_category"]["rea"] <= 2


# ---------------------------------------------------------------------------
# P0-2: Async evidence persistence runs in worker thread without blocking loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_2_async_evidence_retain_runs_off_event_loop(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch.evidence = EvidenceStore(tmp_path / "data")
    orch.evidence_center = types.SimpleNamespace(register=lambda *_a, **_k: None)  # type: ignore[assignment]

    main_tid = threading.get_ident()
    observed_tids: list[int] = []
    orig_put = orch.evidence.put

    def _slow_put(*args: Any, **kwargs: Any) -> dict[str, Any]:
        observed_tids.append(threading.get_ident())
        time.sleep(0.05)
        return orig_put(*args, **kwargs)

    orch.evidence.put = _slow_put  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_async_ev", title="t", provider_id="p1")
    big_payload = {"body_preview": "X" * 25000, "status_code": 200}

    # Verify another coroutine makes progress while evidence disk I/O runs in worker thread.
    ticks = 0

    async def _heartbeat() -> None:
        nonlocal ticks
        for _ in range(4):
            await asyncio.sleep(0.01)
            ticks += 1

    hb = asyncio.create_task(_heartbeat())
    shaped = await orch._shape_tool_result_async(run, "protocol_http_request", big_payload, "call_1")
    await hb

    assert observed_tids and observed_tids[0] != main_tid
    assert ticks >= 2
    parsed = json.loads(shaped)
    assert parsed["truncated"] is True
    assert parsed["evidence_id"].startswith("ev_")
    assert run.perf_metrics["evidence_persist"]["count"] == 1
    assert run.perf_metrics["evidence_persist"]["total_ms"] >= 40.0


# ---------------------------------------------------------------------------
# P0-3: Merged persistence on task_plan and task_checkpoint (1 write, atomic rollback)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_3_task_plan_and_checkpoint_persist_once_and_rollback_on_failure(tmp_path: Path) -> None:
    saved_snapshots: list[dict[str, Any]] = []
    fail_next_save = {"flag": False}

    def _save_agent_run(run_id: str, **kwargs: Any) -> None:
        if fail_next_save["flag"]:
            raise RuntimeError("disk full")
        saved_snapshots.append({"run_id": run_id, **kwargs})

    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
        save_agent_run=_save_agent_run,
    )
    broadcasted: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda ev_type, payload: broadcasted.append({"type": ev_type, "payload": payload}),
    )
    run = ActiveRunState(run_id="r_merge_persist", title="Test", provider_id="p1")

    # 1. task_plan -> EXACTLY ONE save_agent_run call containing BOTH workflow_plan and event!
    res_plan = await orch._execute_tool(
        run,
        "task_plan",
        {"goal": "Analyze site", "steps": [{"id": "s1", "title": "Probe", "status": "in_progress"}]},
    )
    assert res_plan["ok"] is True
    assert len(saved_snapshots) == 1
    assert saved_snapshots[0]["workflow_plan"]["goal"] == "Analyze site"
    assert any(ev.get("kind") == "workflow_plan" for ev in saved_snapshots[0]["events"])
    assert sum(1 for b in broadcasted if b["payload"].get("kind") == "workflow_plan") == 1

    # 2. task_checkpoint (with auto_plan synthesis) -> STILL EXACTLY ONE save_agent_run call!
    saved_snapshots.clear()
    broadcasted.clear()
    res_cp = await orch._execute_tool(
        run,
        "task_checkpoint",
        {
            "label": "Milestone 1",
            "completed": ["Probe"],
            "state": {"stage": "done"},
            "next_action": "Verify",
            "acceptance_criteria": ["Status 200"],
        },
    )
    assert res_cp["ok"] is True
    assert len(saved_snapshots) == 1
    assert saved_snapshots[0]["checkpoint"]["label"] == "Milestone 1"
    ev_kinds = [ev.get("kind") for ev in saved_snapshots[0]["events"]]
    assert "task_checkpoint" in ev_kinds

    # 3. Failed persistence rolls back state + events + event_seq and broadcasts nothing!
    prev_plan = run.workflow_plan
    prev_seq = run.event_seq
    prev_ev_len = len(run.events)
    broadcasted.clear()
    fail_next_save["flag"] = True
    res_fail = await orch._execute_tool(
        run,
        "task_plan",
        {"goal": "Broken Update", "steps": [{"id": "s1", "title": "Fail", "status": "blocked"}]},
    )
    assert res_fail["ok"] is False
    assert run.workflow_plan == prev_plan
    assert run.event_seq == prev_seq
    assert len(run.events) == prev_ev_len
    assert broadcasted == []


# ---------------------------------------------------------------------------
# P1-1: Incremental context estimation & compaction skip cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_incremental_context_fit_and_compaction_cache_hits(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch.diagnostics = types.SimpleNamespace(calibrate=lambda _p, t: t)  # type: ignore[assignment]
    run = ActiveRunState(run_id="r_inc", title="t", provider_id="p1")
    run.messages.append({"role": "user", "content": "Inspect https://example.com"})
    provider = {"id": "p1", "model": "gpt-4o", "context_window": 128000}

    # First call computes & populates cache; second identical call hits cache immediately.
    await orch._fit_context_async(run, model="gpt-4o", explicit_window=128000, emit_notice=False)
    assert run.perf_metrics["context_estimate"]["count"] == 1
    assert run.perf_metrics["context_estimate"]["cache_hits"] == 0

    await orch._fit_context_async(run, model="gpt-4o", explicit_window=128000, emit_notice=False)
    assert run.perf_metrics["context_estimate"]["count"] == 1
    assert run.perf_metrics["context_estimate"]["cache_hits"] == 1

    r1 = await orch._compact_run_context_locked(run, provider, trigger="auto", tools_schema=[])
    assert r1["compacted"] is False
    count_after_first = run.perf_metrics["context_estimate"]["count"]
    r2 = await orch._compact_run_context_locked(run, provider, trigger="auto", tools_schema=[])
    assert r2["compacted"] is False
    assert run.perf_metrics["context_estimate"]["count"] == count_after_first
    assert run.perf_metrics["context_estimate"]["cache_hits"] == 2

    # Appending a new message invalidates the signature cleanly.
    run.messages.append({"role": "assistant", "content": "OK, probing now."})
    await orch._fit_context_async(run, model="gpt-4o", explicit_window=128000, emit_notice=False)
    assert run.perf_metrics["context_estimate"]["count"] == count_after_first + 1


# ---------------------------------------------------------------------------
# P1-2: Per-artifact fingerprint invalidation for REA analysis cache
# ---------------------------------------------------------------------------


def test_p1_2_rea_cache_uses_per_artifact_fingerprint_not_global_epoch(tmp_path: Path) -> None:
    sb_root = tmp_path / "sandbox"
    bundle_dir = sb_root / "artifacts" / "run_fp1" / "web_bundle"
    bundle_dir.mkdir(parents=True)
    app_js = bundle_dir / "app.js"
    app_js.write_text("console.log('v1');", encoding="utf-8")

    tmp_dir = sb_root / "tmp" / "run_fp1"
    tmp_dir.mkdir(parents=True)
    probe_py = tmp_dir / "probe.py"
    probe_py.write_text("print(1)", encoding="utf-8")

    gov = WorkflowGovernor(
        artifact_fingerprint_fn=lambda p: compute_sandbox_artifact_fingerprint(sb_root, p, run_id="fp1")
    )
    args = {"input_path": "/sandbox/artifacts/web_bundle"}
    assert gov.preflight("rea_analyze_js_bundle", args) is None
    gov.observe(
        "rea_analyze_js_bundle",
        args,
        {"tool": "analyze_javascript_application", "is_error": False, "evidence_id": "ev_a1", "parent_evidence_id": "ev_p1"},
    )

    # Writing an UNRELATED script in /sandbox/tmp MUST NOT invalidate web_bundle cache!
    gov.observe("sandbox_fs", {"action": "write", "path": "tmp/probe.py"}, {"ok": True, "path": "/sandbox/tmp/run_fp1/probe.py"})
    hit = gov.preflight("rea_analyze_js_bundle", args)
    assert hit is not None and hit["cached_by_workflow"] is True and hit["evidence_id"] == "ev_a1"

    # Modifying the actual artifact on disk changes its fingerprint -> cache invalidates immediately!
    app_js.write_text("console.log('v2_updated_bundle');", encoding="utf-8")
    assert gov.preflight("rea_analyze_js_bundle", args) is None


# ---------------------------------------------------------------------------
# P1-3: Layered batch tool result sizing (large batch summarizes success, keeps errors full)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_3_layered_batch_sizing_summarizes_large_success_and_keeps_errors_full(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch.evidence = EvidenceStore(tmp_path / "data")
    orch.evidence_center = types.SimpleNamespace(register=lambda *_a, **_k: None)  # type: ignore[assignment]
    run = ActiveRunState(run_id="r_batch_size", title="t", provider_id="p1")

    medium_ok = {"status_code": 200, "body_preview": "A" * 3500}
    medium_err = {"ok": False, "error": "E" * 3500, "error_kind": "fatal"}

    # Single call -> inlined verbatim.
    single_out = await orch._shape_tool_result_async(run, "protocol_http_request", medium_ok, "c1", batch_size=1)
    assert '"truncated": true' not in single_out

    # 5-tool DAG batch -> large successful result automatically retained as summary + evidence_id!
    batch_ok_out = await orch._shape_tool_result_async(run, "protocol_http_request", medium_ok, "c2", batch_size=5)
    parsed_ok = json.loads(batch_ok_out)
    assert parsed_ok["truncated"] is True
    assert parsed_ok["evidence_id"].startswith("ev_")

    # Failed result in a 5-tool batch keeps full error verbatim (never stubbed)!
    batch_err_out = await orch._shape_tool_result_async(run, "protocol_http_request", medium_err, "c3", batch_size=5)
    assert '"truncated": true' not in batch_err_out
    assert "E" * 3500 in batch_err_out

    # Explicit `result_read` stays full even in a 5-tool batch!
    read_out = await orch._shape_tool_result_async(run, "result_read", {"content": "R" * 3500}, "c4", batch_size=5)
    assert '"truncated": true' not in read_out


# ---------------------------------------------------------------------------
# P2: Orchestration performance metrics (TTFT, DAG stats, context estimate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_agent_loop_populates_perf_metrics_including_ttft_and_dag(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        sandbox_root=tmp_path / "sandbox",
        get_provider=lambda *_a, **_k: {"id": "p1", "model": "gpt-4o", "context_window": 128000},
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_run_analysis=lambda _rid: ("auto", []),
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
        find_site_memory_documents=lambda *_a, **_k: [],
        save_agent_run=lambda *_a, **_k: None,
        get_agent_run_meta=lambda *_a, **_k: None,
        get_watchdog_config=lambda: {"mode": "protect", "action_gate": True, "inbound_isolation": True},
        record_watchdog_event=lambda **_k: None,
    )
    async def _slow_rpc(*_a: Any, **_kw: Any) -> dict[str, Any]:
        await asyncio.sleep(0.025)
        return {"status_code": 200, "protocol_supported": True, "body_preview": "ok"}

    rpc = AsyncMock(side_effect=_slow_rpc)

    turn_no = 0

    async def _stream_complete(*_a: Any, on_text_delta=None, **_kw: Any) -> NormalizedLLMResponse:
        nonlocal turn_no
        turn_no += 1
        await asyncio.sleep(0.015)
        if on_text_delta:
            on_text_delta("ok")
        if turn_no == 1:
            return NormalizedLLMResponse(
                content="ok",
                tool_calls=[
                    NormalizedToolCall(id="c1", name="protocol_http_request", arguments={"url": "https://a.example", "browser_id": "b1", "use_active_proxy": False}),
                    NormalizedToolCall(id="c2", name="protocol_http_request", arguments={"url": "https://b.example", "browser_id": "b2", "use_active_proxy": False}),
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            )
        return NormalizedLLMResponse(content="done", tool_calls=[], usage={"prompt_tokens": 140, "completion_tokens": 10})

    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=types.SimpleNamespace(sandbox_rpc=rpc, gateway_request=AsyncMock(return_value={"ok": True})),
        mail_gw=AsyncMock(),
        llm_gw=types.SimpleNamespace(stream_complete=_stream_complete),  # type: ignore[arg-type]
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    orch._persist_run = lambda *_a, **_k: None  # type: ignore[method-assign]

    run = ActiveRunState(run_id="r_metrics", title="t", provider_id="p1")
    run.messages.append({"role": "user", "content": "check two urls"})
    await orch._agent_loop(run)

    pm = run.perf_metrics
    assert pm["dag"]["batches"] == 1
    assert pm["dag"]["nodes"] == 2
    assert pm["dag"]["peak_concurrency"] == 2
    assert pm["llm_ttft"]["count"] == 2
    assert pm["llm_ttft"]["min_ms"] is not None and pm["llm_ttft"]["min_ms"] >= 10.0
    assert pm["context_estimate"]["count"] >= 2

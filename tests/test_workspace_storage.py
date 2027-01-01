import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from sandbox import path_guard


def test_session_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    first = path_guard.resolve_output_path("sample.py", "first")
    assert first == root / "tmp/run_first/sample.py"
    assert path_guard.resolve_output_path(str(first), "first") == first
    assert path_guard.resolve_output_path("sample.py", "second") != first
    assert path_guard.resolve_output_path("result.txt", "first", persist=True) == root / "workspace/run_first/result.txt"
    (root / "tmp/run_first/link").symlink_to(root)
    for filename in ("link/bad", "../bad", "workspace/bad.py", "/outside"):
        with pytest.raises(path_guard.SandboxBoundaryError):
            path_guard.resolve_output_path(filename, "first")
    with pytest.raises(path_guard.SandboxBoundaryError):
        path_guard.resolve_output_path("sample.py", "first", persist=True)


def test_cleanup_scopes_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)
    root = app.state.store.sandbox_root
    for name in ("tmp", "workspace", "artifacts"):
        folder = root / name / "nested"
        folder.mkdir()
        (folder / "file").write_text("test")
    (root / "tmp/link").symlink_to(root / "artifacts/nested")

    def cleanup(scope: str, confirm: bool = True):
        return client.post("/api/sandbox/fs/cleanup", json={"scope": scope, "confirm": confirm})

    assert cleanup("tmp").status_code == 401
    assert client.post("/api/auth/setup", json={"password": secrets.token_urlsafe(24)}).is_success
    assert cleanup("invalid_scope").status_code == 422
    assert cleanup("tmp", False).status_code == 422
    assert client.delete("/api/sandbox/fs/delete", params={"path": "tmp"}).status_code == 400
    active = app.state.orchestrator.active_runs
    for status in ("running", "waiting_for_human"):
        active["first"] = SimpleNamespace(status=status, task=None)
        assert cleanup("both").status_code == 409
        assert cleanup("artifacts").status_code == 409
        assert cleanup("all").status_code == 409
    active.clear()
    assert cleanup("tmp").json()["removed"] == 2
    assert (root / "workspace/nested/file").is_file()
    (root / "tmp").rmdir()
    (root / "tmp").symlink_to(root / "artifacts")
    assert cleanup("both").status_code == 403
    (root / "tmp").unlink()
    assert cleanup("both").json()["removed"] == 1
    assert cleanup("workspace").json()["removed"] == 0
    # Legacy "both" keeps artifacts untouched; explicit "artifacts" cleans artifacts safely.
    assert (root / "artifacts/nested/file").is_file()
    assert cleanup("artifacts").json()["removed"] == 1
    assert not (root / "artifacts/nested").exists()

    # Scope "all" cleans tmp, artifacts, and workspace together.
    for name in ("tmp", "workspace", "artifacts"):
        folder = root / name / "batch_item"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "data.bin").write_bytes(b"123")
    assert cleanup("all").json()["removed"] == 3
    for name in ("tmp", "workspace", "artifacts"):
        assert not (root / name / "batch_item").exists()


def test_cleanup_stale_artifact_dirs_and_reaper_skips_flush(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import os
    import time
    from unittest.mock import AsyncMock

    from tests.test_v194_round3_fixes import _import_sandbox_modules

    camoucat_mod, _chrome_mod, _srv_mod = _import_sandbox_modules(monkeypatch, tmp_path)
    CamoucatSessionPool = camoucat_mod.CamoucatSessionPool

    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True)

    now = time.time()
    old_ts = now - 90000.0  # > 24h
    fresh_ts = now - 100.0

    stale_dir = artifacts / "run_old_capture"
    stale_sub = stale_dir / "run_old_capture_default"
    stale_sub.mkdir(parents=True)
    stale_har = stale_sub / "network.har"
    stale_har.write_text("{}", encoding="utf-8")
    for p in (stale_har, stale_sub, stale_dir):
        os.utime(p, (old_ts, old_ts))

    active_dir = artifacts / "run_live_job"
    active_dir.mkdir(parents=True)
    active_har = active_dir / "network.har"
    active_har.write_text("{}", encoding="utf-8")
    for p in (active_har, active_dir):
        os.utime(p, (old_ts, old_ts))

    fresh_dir = artifacts / "run_recent"
    fresh_dir.mkdir(parents=True)
    fresh_har = fresh_dir / "network.har"
    fresh_har.write_text("{}", encoding="utf-8")
    for p in (fresh_har, fresh_dir):
        os.utime(p, (fresh_ts, fresh_ts))

    # P1-02: Deep nested multi-browser artifact freshly updated while all ancestors are >24h old MUST be preserved!
    deep_root = artifacts / "run_deep"
    deep_leaf = deep_root / "browsers" / "secondary" / "capture1"
    deep_leaf.mkdir(parents=True)
    deep_har = deep_leaf / "network.har"
    deep_har.write_text('{"log":{}}', encoding="utf-8")
    for anc in (deep_leaf, deep_root / "browsers" / "secondary", deep_root / "browsers", deep_root):
        os.utime(anc, (old_ts, old_ts))
    os.utime(deep_har, (fresh_ts, fresh_ts))

    # P1-02: Non-managed custom directory & file under artifacts/ must NEVER be auto-deleted!
    other_dir = artifacts / "other"
    other_dir.mkdir(parents=True)
    other_file = other_dir / "notes.txt"
    other_file.write_text("keep me", encoding="utf-8")
    for p in (other_file, other_dir):
        os.utime(p, (old_ts, old_ts))

    # P1-02: Budget overflow (exceeding max_entries) must fail closed and skip deletion!
    budget_dir = artifacts / "run_huge_stale"
    budget_dir.mkdir(parents=True)
    for i in range(6):
        f = budget_dir / f"f{i}.txt"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old_ts, old_ts))
    os.utime(budget_dir, (old_ts, old_ts))

    # P1-02: Directory containing an inner symlink must fail closed and skip deletion!
    inner_sym_dir = artifacts / "run_inner_sym"
    inner_sym_dir.mkdir(parents=True)
    (inner_sym_dir / "escape").symlink_to(other_dir)
    os.utime(inner_sym_dir, (old_ts, old_ts))

    # Stale top-level symlink must never be followed or deleted
    outside = root / "outside_keep"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    (artifacts / "run_symlink").symlink_to(outside)

    removed = path_guard.cleanup_stale_artifact_dirs(
        max_age_sec=86400.0,
        active_run_ids={"run_live_job"},
        now=now,
        max_entries=4,
    )
    assert removed == 1
    assert not stale_dir.exists()
    assert active_dir.exists()
    assert fresh_dir.exists()
    assert deep_har.is_file()
    assert other_file.is_file()
    assert budget_dir.exists()
    assert inner_sym_dir.exists()
    assert (outside / "keep.txt").is_file()

    # With normal entry budget, genuinely stale `run_huge_stale` is cleaned while deep/other/symlink stay safe
    removed2 = path_guard.cleanup_stale_artifact_dirs(
        max_age_sec=86400.0,
        active_run_ids={"run_live_job"},
        now=now,
    )
    assert removed2 == 1
    assert not budget_dir.exists()
    assert deep_har.is_file()
    assert other_file.is_file()
    assert inner_sym_dir.exists()

    # Exceeding max_depth fails closed even when every file is stale!
    very_deep = artifacts / "run_overdepth" / "a" / "b" / "c" / "d"
    very_deep.mkdir(parents=True)
    vd_file = very_deep / "old.txt"
    vd_file.write_text("old", encoding="utf-8")
    for p in (vd_file, very_deep, very_deep.parent, very_deep.parent.parent, very_deep.parent.parent.parent, artifacts / "run_overdepth"):
        os.utime(p, (old_ts, old_ts))
    assert path_guard.cleanup_stale_artifact_dirs(
        max_age_sec=86400.0, active_run_ids={"run_live_job"}, now=now, max_depth=2
    ) == 0
    assert vd_file.is_file()
    assert path_guard.cleanup_stale_artifact_dirs(
        max_age_sec=86400.0, active_run_ids={"run_live_job"}, now=now, max_depth=16
    ) == 1
    assert not (artifacts / "run_overdepth").exists()

    # Idle session reaper must close with flush_artifacts=False so finished/manual sessions
    # never re-dump HAR files onto disk after cleanup.
    async def _check_reaper():
        pool = CamoucatSessionPool(max_sessions=2)
        fake_mgr = SimpleNamespace(
            session_id="run_idle::default",
            run_id="run_idle",
            last_active_at=now - 3600.0,
            display=SimpleNamespace(display=":99", vnc_port=5900, managed=False),
            close=AsyncMock(return_value={}),
            touch=lambda: None,
        )
        pool.sessions["run_idle::default"] = fake_mgr  # type: ignore[assignment]
        reaped = await pool.reap_idle_sessions(idle_ttl_sec=600.0)
        assert reaped == ["run_idle::default"]
        fake_mgr.close.assert_awaited_once()
        assert fake_mgr.close.await_args.kwargs.get("flush_artifacts") is False

    asyncio.run(_check_reaper())


def test_r3_p1_03_stale_artifact_reclamation_protects_all_sandbox_and_host_active_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os
    import time
    from unittest.mock import AsyncMock

    from host.resource_monitor import ResourceLeakMonitor
    from host.state_db import HostStateStore
    from tests.test_v194_round3_fixes import _import_sandbox_modules

    _cam_mod, _chr_mod, srv_mod = _import_sandbox_modules(monkeypatch, tmp_path)
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    monkeypatch.setattr(srv_mod, "SANDBOX_ROOT", root)
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    now = time.time()
    old_ts = now - 90000.0

    def _make_stale_run(name: str) -> Path:
        d = artifacts / name
        d.mkdir(parents=True, exist_ok=True)
        f = d / "network.har"
        f.write_text("{}", encoding="utf-8")
        os.utime(f, (old_ts, old_ts))
        os.utime(d, (old_ts, old_ts))
        return d

    d_cancellable = _make_stale_run("run_live_action")
    d_python = _make_stale_run("run_py_job")
    d_rea = _make_stale_run("run_rea_job")
    d_host_hitl = _make_stale_run("run_host_hitl")
    d_expired = _make_stale_run("run_truly_dead")

    async def _run_checks():
        # 1. Active `_run_cancellable` task (with 0 browser sessions!), Python proc, REA env proc,
        #    AND caller-supplied Host `waiting_for_human` run MUST all be protected!
        gate = asyncio.Event()
        action_task = asyncio.create_task(srv_mod._run_cancellable(gate.wait(), run_id="run_live_action"))
        await asyncio.sleep(0)  # allow task to register in _active_action_tasks

        monkeypatch.setattr(
            srv_mod,
            "list_active_python_subprocesses",
            lambda *a, **kw: [{"kind": "python", "run_id": "run_py_job", "session_id": "", "alive": True}],
        )
        monkeypatch.setattr(
            srv_mod.rea_client,
            "subprocess_status",
            lambda *a, **kw: {
                "mcp": {"running": True, "busy_rpc": True, "busy_rpc_run_id": "run_rea_job"},
                "env_procs": [],
            },
        )
        try:
            removed, protected_count, deferred = srv_mod._cleanup_stale_artifacts_sync(
                max_age_sec=86400.0,
                active_run_ids={"run_host_hitl"},
                now=now,
            )
            assert deferred is False
            assert removed == 1
            assert protected_count >= 4
            assert d_cancellable.exists()
            assert d_python.exists()
            assert d_rea.exists()
            assert d_host_hitl.exists()
            assert not d_expired.exists()

            # 2. Unscoped busy REA RPC must fail closed and delete NOTHING!
            d_expired2 = _make_stale_run("run_dead_during_unscoped")
            monkeypatch.setattr(
                srv_mod.rea_client,
                "subprocess_status",
                lambda *a, **kw: {
                    "mcp": {"running": True, "busy_rpc": True, "busy_rpc_run_id": ""},
                    "env_procs": [],
                },
            )
            rem2, _, deferred2 = srv_mod._cleanup_stale_artifacts_sync(max_age_sec=86400.0, now=now)
            assert deferred2 is True
            assert rem2 == 0
            assert d_expired2.exists()
        finally:
            gate.set()
            await action_task

        # 3. Host ResourceLeakMonitor.cleanup_stale_sandbox_artifacts unions RAM + DB active runs
        #    and fails closed if SQLite enumeration errors.
        store = HostStateStore(data_dir=tmp_path / "host_data")
        try:
            store.save_agent_run(
                "run_db_hitl",
                title="Waiting in DB",
                provider_id="p1",
                status="waiting_for_human",
                messages=[],
                events=[],
                usage={},
            )
            store.save_agent_run(
                "run_db_done",
                title="Completed in DB",
                provider_id="p1",
                status="completed",
                messages=[],
                events=[],
                usage={},
            )
            docker_mgr = SimpleNamespace(
                sandbox_rpc=AsyncMock(
                    side_effect=[
                        {
                            "protocol": "two_phase_v1",
                            "dry_run": True,
                            "removed": 0,
                            "candidates": [{"scope": "run_db_done", "newest_mtime": old_ts}],
                            "protected_count": 2,
                        },
                        {
                            "protocol": "two_phase_v1",
                            "status": "completed",
                            "removed": 1,
                            "removed_scopes": ["run_db_done"],
                            "skipped_scopes": [],
                            "protected_count": 2,
                        },
                    ]
                )
            )
            orch = SimpleNamespace(
                active_runs={
                    "run_ram_running": SimpleNamespace(status="running", task=None),
                    "run_ram_stopped": SimpleNamespace(status="stopped", task=None),
                }
            )
            mon = ResourceLeakMonitor(
                store=store,
                docker_mgr=docker_mgr,
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )
            res = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert res["removed"] == 1
            assert docker_mgr.sandbox_rpc.await_count == 2
            preview_call = docker_mgr.sandbox_rpc.await_args_list[0]
            assert preview_call.args == ("POST", "fs/stale_artifacts/preview")
            sent_body = preview_call.kwargs["json_body"]
            assert set(sent_body["active_run_ids"]) == {"run_db_hitl", "run_ram_running"}
            commit_call = docker_mgr.sandbox_rpc.await_args_list[1]
            assert commit_call.args == ("POST", "fs/stale_artifacts/commit")
            assert commit_call.kwargs["json_body"]["target_scopes"] == ["run_db_done"]

            # Fail closed on DB error: sandbox_rpc MUST NOT be called!
            docker_mgr.sandbox_rpc.reset_mock()
            monkeypatch.setattr(store, "list_active_agent_run_ids", lambda: (_ for _ in ()).throw(RuntimeError("db locked")))
            res_fail = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert res_fail.get("skipped") is True
            docker_mgr.sandbox_rpc.assert_not_awaited()
        finally:
            store.reset_connections()

    asyncio.run(_run_checks())


def test_r4_p1_01_two_phase_artifact_cleanup_coordinates_with_run_resumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4 P1-01: a run resumed after the Phase 1 Host snapshot must NEVER have its artifacts deleted,
    and per-scope leases must serialize concurrent resumption + release cleanly on RPC error."""
    import asyncio
    import os
    from types import SimpleNamespace

    from host.agent_orchestrator import AgentOrchestrator
    from host.resource_monitor import ResourceLeakMonitor
    from host.state_db import HostStateStore
    from tests.test_v194_round3_fixes import _import_sandbox_modules

    _cam_mod, _chr_mod, srv_mod = _import_sandbox_modules(monkeypatch, tmp_path)
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    monkeypatch.setattr(srv_mod, "SANDBOX_ROOT", root)

    artifacts = root / "artifacts"
    now = 1_800_000_000.0
    old_ts = now - 90_000.0
    fresh_ts = now - 10.0

    def _seed_stale(run_dir: str, rel: str = "network.har", mtime: float = old_ts) -> Path:
        p = artifacts / run_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("data", encoding="utf-8")
        os.utime(p, (mtime, mtime))
        cur = p.parent
        while cur != artifacts:
            os.utime(cur, (old_ts, old_ts))
            cur = cur.parent
        return p

    _seed_stale("run_stale")
    _seed_stale("run_resumed")
    _seed_stale("run_touched")
    _seed_stale("run_waiting")
    _seed_stale("run_deep", "browsers/secondary/capture1/network.har", mtime=fresh_ts)
    (artifacts / "other").mkdir(parents=True, exist_ok=True)
    (artifacts / "other" / "notes.txt").write_text("keep", encoding="utf-8")
    os.utime(artifacts / "other" / "notes.txt", (old_ts, old_ts))
    os.utime(artifacts / "other", (old_ts, old_ts))

    async def _run_scenario() -> None:
        store = HostStateStore(data_dir=tmp_path / "host_data")
        try:
            store.save_agent_run(
                "run_waiting",
                title="Waiting",
                provider_id="p1",
                status="waiting_for_human",
                messages=[],
                events=[],
                usage={},
            )
            store.save_agent_run(
                "run_resumed",
                title="Resumed",
                provider_id="p1",
                status="completed",
                messages=[],
                events=[],
                usage={},
            )
            store.save_agent_run(
                "run_stale",
                title="Stale",
                provider_id="p1",
                status="completed",
                messages=[],
                events=[],
                usage={},
            )

            # Build real AgentOrchestrator (to exercise real per-scope lease & protection primitives)
            orch = AgentOrchestrator(
                store=store,
                docker_mgr=SimpleNamespace(),
                mail_gw=SimpleNamespace(),
                llm_gw=SimpleNamespace(),
                event_broadcaster=lambda *_a, **_kw: None,
            )

            rpc_calls: list[dict] = []
            commit_gate = asyncio.Event()
            commit_started = asyncio.Event()

            async def _fake_sandbox_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
                assert method == "POST"
                assert path in ("fs/stale_artifacts/preview", "fs/stale_artifacts/commit")
                body = dict(json_body or {})
                rpc_calls.append({"path": path, **body})
                if path == "fs/stale_artifacts/preview":
                    # T0: Phase 1 scan happens while `run_resumed` is STILL completed!
                    cands, prot, deferred = srv_mod._scan_stale_artifacts_sync(
                        max_age_sec=86400.0,
                        active_run_ids=set(body.get("active_run_ids") or []),
                        now=now,
                    )
                    # T1-T2: Immediately after Phase 1 scan (simulating RPC latency),
                    # `run_resumed` transitions to `running` in Host RAM + SQLite WITHOUT calling sandbox yet!
                    orch.active_runs["run_resumed"] = SimpleNamespace(status="running", task=None)
                    store.save_agent_run(
                        "run_resumed",
                        title="Resumed",
                        provider_id="p1",
                        status="running",
                        messages=[],
                        events=[],
                        usage={},
                    )
                    # Also simulate `run_touched` getting a brand-new write after Phase 1 scan!
                    touched_file = artifacts / "run_touched" / "new_shot.png"
                    touched_file.write_text("fresh", encoding="utf-8")
                    os.utime(touched_file, (old_ts + 5.0, old_ts + 5.0))
                    return {
                        "protocol": "two_phase_v1",
                        "dry_run": True,
                        "removed": 0,
                        "candidates": cands,
                        "protected_count": prot,
                        "deferred_unscoped_activity": deferred,
                    }

                # Phase 2 commit: pause briefly so we can verify concurrent `_acquire_run_artifact_protection`
                # blocks on the active lease for `run_stale` and releases cleanly once commit finishes.
                commit_started.set()
                await commit_gate.wait()
                detail = srv_mod._cleanup_stale_artifacts_detailed_sync(
                    max_age_sec=86400.0,
                    active_run_ids=set(body.get("active_run_ids") or []),
                    now=now,
                    target_scopes=set(body.get("target_scopes") or []),
                    expected_mtimes=dict(body.get("expected_mtimes") or {}),
                )
                return {
                    "protocol": "two_phase_v1",
                    "status": "completed",
                    "dry_run": False,
                    "removed": detail["removed"],
                    "removed_scopes": detail["removed_scopes"],
                    "skipped_scopes": detail["skipped_scopes"],
                    "protected_count": detail["protected_count"],
                    "deferred_unscoped_activity": detail["deferred"],
                }

            mon = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_fake_sandbox_rpc),
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )

            cleanup_task = asyncio.create_task(mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0))
            await asyncio.wait_for(commit_started.wait(), timeout=5.0)

            # Verify Phase 2 leased `run_stale` (and NOT `run_resumed`), and concurrent start on `run_stale` waits!
            assert "run_stale" in orch._artifact_reclaim_leases
            assert "run_resumed" not in orch._artifact_reclaim_leases

            waiter_done = False

            async def _concurrent_resume_stale() -> None:
                nonlocal waiter_done
                sc = await orch._acquire_run_artifact_protection("run_stale", timeout_sec=5.0)
                waiter_done = True
                orch._release_run_artifact_protection(sc)

            waiter_task = asyncio.create_task(_concurrent_resume_stale())
            await asyncio.sleep(0.05)
            assert waiter_done is False, "Concurrent resumption on leased scope must wait until Phase 2 completes"

            commit_gate.set()
            res = await cleanup_task
            await asyncio.wait_for(waiter_task, timeout=5.0)
            assert waiter_done is True
            assert orch._artifact_reclaim_leases == {}

            # Assertions: ONLY run_stale was deleted! run_resumed, run_touched, run_waiting, run_deep, other all survive!
            assert len(rpc_calls) == 2
            assert rpc_calls[0]["path"] == "fs/stale_artifacts/preview"
            assert rpc_calls[1]["path"] == "fs/stale_artifacts/commit"
            assert "run_resumed" not in rpc_calls[1]["target_scopes"]
            assert "run_stale" in rpc_calls[1]["target_scopes"]
            assert res["removed"] == 1
            assert res["removed_scopes"] == ["run_stale"]
            assert "run_resumed" in res["skipped_resumed"]
            assert "run_touched" in res["skipped_resumed"]

            assert not (artifacts / "run_stale").exists()
            assert (artifacts / "run_resumed" / "network.har").exists()
            assert (artifacts / "run_touched" / "network.har").exists()
            assert (artifacts / "run_waiting" / "network.har").exists()
            assert (artifacts / "run_deep" / "browsers" / "secondary" / "capture1" / "network.har").exists()
            assert (artifacts / "other" / "notes.txt").exists()

            # Verify leases are always released when Phase 2 RPC fails deterministically (HTTP 403/400)
            _seed_stale("run_timeout_case")

            async def _failing_phase2_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
                if path == "fs/stale_artifacts/preview":
                    return {
                        "protocol": "two_phase_v1",
                        "dry_run": True,
                        "removed": 0,
                        "candidates": [{"scope": "run_timeout_case", "newest_mtime": old_ts}],
                    }
                raise RuntimeError("Sandbox error (403): forbidden")

            mon_err = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_failing_phase2_rpc),
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )
            err_res = await mon_err.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert err_res.get("skipped") is True
            assert orch._artifact_reclaim_leases == {}
            assert (artifacts / "run_timeout_case" / "network.har").exists()
        finally:
            store.reset_connections()

    asyncio.run(_run_scenario())


def test_r5_p1_03_older_sandbox_without_two_phase_preview_route_never_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 5 P1-03: an older Sandbox container that only exposes legacy `POST /fs/cleanup_stale_artifacts`
    (ignoring extra `dry_run` fields) must NEVER be probed via that mutating endpoint; Host calls read-only
    `POST /fs/stale_artifacts/preview`, receives 404, and skips safely with zero deletions."""
    import asyncio
    import os
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic import BaseModel, Field

    from host.resource_monitor import ResourceLeakMonitor
    from host.state_db import HostStateStore

    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    stale_file = root / "artifacts" / "run_legacy_keep" / "network.har"
    stale_file.parent.mkdir(parents=True, exist_ok=True)
    stale_file.write_text("keep-me", encoding="utf-8")
    old_ts = 1_700_000_000.0
    os.utime(stale_file, (old_ts, old_ts))
    os.utime(stale_file.parent, (old_ts, old_ts))

    legacy_app = FastAPI()
    legacy_calls: list[dict] = []

    class _LegacyCleanupReq(BaseModel):
        max_age_sec: float = 86400.0
        active_run_ids: list[str] = Field(default_factory=list)

    @legacy_app.post("/fs/cleanup_stale_artifacts")
    async def _legacy_cleanup(req: _LegacyCleanupReq) -> dict:
        legacy_calls.append(req.model_dump())
        removed = path_guard.cleanup_stale_artifact_dirs(
            max_age_sec=req.max_age_sec,
            active_run_ids=set(req.active_run_ids),
        )
        return {"removed": removed}

    legacy_client = TestClient(legacy_app)

    async def _legacy_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
        resp = legacy_client.request(method, f"/{path.lstrip('/')}", json=json_body)
        if resp.status_code >= 400:
            raise RuntimeError(f"Sandbox error ({resp.status_code}): {resp.text}")
        return resp.json()

    async def _run() -> None:
        store = HostStateStore(data_dir=tmp_path / "host_data")
        try:
            mon = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_legacy_rpc),
                orchestrator=SimpleNamespace(active_runs={}),
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )
            res = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert res.get("skipped") is True
            assert res.get("unsupported") is True
            assert res.get("removed") == 0
            assert legacy_calls == [], f"Legacy mutating endpoint must never be called: {legacy_calls}"
            assert stale_file.exists(), "Older sandbox must never delete artifacts during capability probe!"
        finally:
            store.reset_connections()

    asyncio.run(_run())


def test_r5_p1_01_timed_out_commit_keeps_lease_reconciles_and_cancels_background_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 5 P1-01: when Phase 2 commit times out while Sandbox's worker thread is still running:
    1. Host MUST keep the per-scope reclaim lease HELD (never releasing it in `finally`) so a concurrent
       resumption on `run_resume2` cannot run while Sandbox might delete its artifacts.
    2. Host automatically requests cooperative cancellation via `/fs/stale_artifacts/operations/{op_id}/cancel`.
    3. Once the Sandbox worker observes cancel before `shutil.rmtree` and exits, Host reconciles the terminal
       state, releases the lease, preserves `run_resume2`, and replaying the same `operation_id` is idempotent.
    4. If a timed-out op had already deleted `run_gone` before cancel arrived, reconciliation records the real
       audit entry (`removed_dirs == 1`) and releases the lease."""
    import asyncio
    import os
    import threading
    from types import SimpleNamespace

    from host.agent_orchestrator import AgentOrchestrator
    from host.resource_monitor import ResourceLeakMonitor
    from host.state_db import HostStateStore
    from tests.test_v194_round3_fixes import _import_sandbox_modules

    _cam_mod, _chr_mod, srv_mod = _import_sandbox_modules(monkeypatch, tmp_path)
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    monkeypatch.setattr(srv_mod, "SANDBOX_ROOT", root)

    artifacts = root / "artifacts"
    old_ts = 1_700_000_000.0
    p_resume2 = artifacts / "run_resume2" / "network.har"
    p_resume2.parent.mkdir(parents=True, exist_ok=True)
    p_resume2.write_text("precious-har", encoding="utf-8")
    os.utime(p_resume2, (old_ts, old_ts))
    os.utime(p_resume2.parent, (old_ts, old_ts))

    worker_entered = threading.Event()
    worker_release = threading.Event()
    orig_detailed = srv_mod._cleanup_stale_artifacts_detailed_sync

    def _pausing_detailed_sync(**kwargs):
        worker_entered.set()
        worker_release.wait(timeout=10.0)
        return orig_detailed(**kwargs)

    monkeypatch.setattr(srv_mod, "_cleanup_stale_artifacts_detailed_sync", _pausing_detailed_sync)

    async def _run() -> None:
        store = HostStateStore(data_dir=tmp_path / "host_data")
        try:
            orch = AgentOrchestrator(
                store=store,
                docker_mgr=SimpleNamespace(),
                mail_gw=SimpleNamespace(),
                llm_gw=SimpleNamespace(),
                event_broadcaster=lambda *_a, **_kw: None,
            )

            bg_commit_tasks: list[asyncio.Task] = []

            async def _timeout_sim_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
                if path == "fs/stale_artifacts/preview":
                    req = srv_mod.StaleArtifactsPreviewRequest(**(json_body or {}))
                    return await srv_mod.fs_stale_artifacts_preview(req)
                if path == "fs/stale_artifacts/commit":
                    req = srv_mod.StaleArtifactsCommitRequest(**(json_body or {}))
                    # Start the REAL Sandbox commit endpoint (spawning its real worker thread)
                    # and simulate Host HTTP ReadTimeout while the Sandbox thread is STILL running!
                    t = asyncio.create_task(srv_mod.fs_stale_artifacts_commit(req))
                    bg_commit_tasks.append(t)
                    await asyncio.to_thread(worker_entered.wait, 5.0)
                    raise TimeoutError("simulated Host RPC ReadTimeout while sandbox thread is active")
                if path.startswith("fs/stale_artifacts/operations/") and path.endswith("/cancel"):
                    op_id = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_cancel(op_id)
                if path.startswith("fs/stale_artifacts/operations/"):
                    op_id = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_status(op_id)
                raise AssertionError(f"Unexpected RPC: {method} {path}")

            mon = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_timeout_sim_rpc),
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )

            # 1. Host Phase 2 times out while Sandbox worker is paused before rmtree
            res = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            op_id = res["operation_id"]
            assert res["skipped"] is True
            assert res["outcome_unknown"] is True
            assert "run_resume2" in res["held_leases"]
            # Lease MUST still be held!
            assert "run_resume2" in orch._artifact_reclaim_leases
            assert op_id in mon._pending_cleanup_ops

            # Sandbox has recorded the op as `running` with `cancel_requested=True`!
            st_mid = await srv_mod.fs_stale_artifacts_operation_status(op_id)
            assert st_mid["found"] is True
            assert st_mid["status"] == "running"
            assert st_mid["cancel_requested"] is True

            # Concurrent resumption attempt on `run_resume2` is BLOCKED while Sandbox worker is still running!
            with pytest.raises(RuntimeError, match="历史产物正在清理"):
                await orch._acquire_run_artifact_protection("run_resume2", timeout_sec=0.2)

            # 2. Unblock Sandbox worker -> observes cancel_check() before shutil.rmtree -> exits cleanly as `cancelled`
            worker_release.set()
            worker_res = await asyncio.wait_for(bg_commit_tasks[0], timeout=5.0)
            assert worker_res["status"] == "cancelled"
            assert worker_res["removed"] == 0
            assert p_resume2.exists(), "Cancelled sandbox worker must NOT delete run_resume2!"

            # 3. Reconcile releases lease cleanly and unlocks resumption!
            rec_res = await mon.reconcile_pending_artifact_cleanups(cancel_if_running=False)
            assert rec_res["pending"] == 0
            assert rec_res["resolved"] == 1
            assert "run_resume2" not in orch._artifact_reclaim_leases
            assert op_id not in mon._pending_cleanup_ops

            sc = await orch._acquire_run_artifact_protection("run_resume2", timeout_sec=1.0)
            orch._release_run_artifact_protection(sc)
            assert p_resume2.exists()

            # 4. Idempotent replay of the same operation_id returns stored final state without deleting!
            replay = await srv_mod.fs_stale_artifacts_commit(
                srv_mod.StaleArtifactsCommitRequest(
                    operation_id=op_id,
                    max_age_sec=86400.0,
                    target_scopes=["run_resume2"],
                )
            )
            assert replay["operation_id"] == op_id
            assert replay["status"] == "cancelled"
            assert replay["removed"] == 0
            assert p_resume2.exists()

            # 5. If a timed-out op had ALREADY completed deletion on Sandbox before Host reconciled,
            # reconciliation releases the lease AND records the real audit log entry.
            monkeypatch.setattr(srv_mod, "_cleanup_stale_artifacts_detailed_sync", orig_detailed)
            p_gone = artifacts / "run_gone" / "old.har"
            p_gone.parent.mkdir(parents=True, exist_ok=True)
            p_gone.write_text("stale", encoding="utf-8")
            os.utime(p_gone, (old_ts, old_ts))
            os.utime(p_gone.parent, (old_ts, old_ts))

            async def _timeout_after_done_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
                if path == "fs/stale_artifacts/preview":
                    return {
                        "protocol": "two_phase_v1",
                        "dry_run": True,
                        "removed": 0,
                        "candidates": [{"scope": "run_gone", "newest_mtime": old_ts}],
                        "protected_count": 0,
                    }
                if path == "fs/stale_artifacts/commit":
                    # Sandbox finishes deletion, then response drops on the wire!
                    req = srv_mod.StaleArtifactsCommitRequest(**(json_body or {}))
                    await srv_mod.fs_stale_artifacts_commit(req)
                    raise TimeoutError("response lost on the wire after sandbox completed")
                if path.startswith("fs/stale_artifacts/operations/") and path.endswith("/cancel"):
                    op2 = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_cancel(op2)
                if path.startswith("fs/stale_artifacts/operations/"):
                    op2 = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_status(op2)
                raise AssertionError(f"Unexpected RPC: {method} {path}")

            mon2 = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_timeout_after_done_rpc),
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )
            res2 = await mon2.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert res2["outcome_unknown"] is False
            assert res2["removed"] == 1
            assert not p_gone.exists()
            assert "run_gone" not in orch._artifact_reclaim_leases
            audits = store.list_audit_logs(category="sandbox_fs", limit=10)["logs"]
            assert any(
                a.get("action") == "auto_cleanup_stale_artifacts"
                and a.get("detail", {}).get("operation_id") == res2["operation_id"]
                and a.get("detail", {}).get("reconciled_after_timeout") is True
                and a.get("detail", {}).get("removed_dirs") == 1
                for a in audits
            )

            # Cancel any lingering background reconcile task cleanly
            if mon._pending_reconcile_task is not None and not mon._pending_reconcile_task.done():
                mon._pending_reconcile_task.cancel()
        finally:
            store.reset_connections()

    asyncio.run(_run())


def test_r6_p1_01_cancel_before_late_commit_plants_tombstone_and_blocks_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 P1-01: if Host times out and calls `/cancel` BEFORE a delayed Phase 2 `commit`
    arrives at Sandbox, Sandbox MUST plant a TTL cancel tombstone and return `cancelled`. Once
    Host releases the lease and the user resumes the run, the late `commit` hitting the tombstone
    MUST immediately return `cancelled` without deleting the resumed task's artifacts."""
    import asyncio
    import os
    from types import SimpleNamespace

    from host.agent_orchestrator import AgentOrchestrator
    from host.resource_monitor import ResourceLeakMonitor
    from host.state_db import HostStateStore
    from tests.test_v194_round3_fixes import _import_sandbox_modules

    _cam_mod, _chr_mod, srv_mod = _import_sandbox_modules(monkeypatch, tmp_path)
    root = tmp_path.resolve()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)
    monkeypatch.setattr(srv_mod, "SANDBOX_ROOT", root)

    artifacts = root / "artifacts"
    old_ts = 1_700_000_000.0
    p_late = artifacts / "run_late_commit" / "network.har"
    p_late.parent.mkdir(parents=True, exist_ok=True)
    p_late.write_text("must-survive", encoding="utf-8")
    os.utime(p_late, (old_ts, old_ts))
    os.utime(p_late.parent, (old_ts, old_ts))

    async def _run() -> None:
        store = HostStateStore(data_dir=tmp_path / "host_data")
        try:
            orch = AgentOrchestrator(
                store=store,
                docker_mgr=SimpleNamespace(),
                mail_gw=SimpleNamespace(),
                llm_gw=SimpleNamespace(),
                event_broadcaster=lambda *_a, **_kw: None,
            )
            delayed_commit_payload: dict = {}

            async def _delayed_commit_rpc(method: str, path: str, *, json_body=None, timeout=15.0):
                if path == "fs/stale_artifacts/preview":
                    req = srv_mod.StaleArtifactsPreviewRequest(**(json_body or {}))
                    return await srv_mod.fs_stale_artifacts_preview(req)
                if path == "fs/stale_artifacts/commit":
                    # Capture commit payload without delivering to Sandbox yet — simulate network delay
                    # causing Host to time out BEFORE Sandbox even receives the commit!
                    delayed_commit_payload.update(dict(json_body or {}))
                    raise TimeoutError("commit delayed in transit")
                if path.startswith("fs/stale_artifacts/operations/") and path.endswith("/cancel"):
                    op_id = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_cancel(op_id)
                if path.startswith("fs/stale_artifacts/operations/"):
                    op_id = path.split("/")[3]
                    return await srv_mod.fs_stale_artifacts_operation_status(op_id)
                raise AssertionError(f"Unexpected RPC: {method} {path}")

            mon = ResourceLeakMonitor(
                store=store,
                docker_mgr=SimpleNamespace(sandbox_rpc=_delayed_commit_rpc),
                orchestrator=orch,
                llm_gw=None,
                mail_gw=None,
                remote_approval=None,
            )

            # 1. Host times out on Phase 2 commit, calls `/cancel` on Sandbox BEFORE commit arrives ->
            #    Sandbox plants a cancel tombstone and returns `status == "cancelled"`.
            res = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            op_id = res["operation_id"]
            assert op_id == delayed_commit_payload["operation_id"]
            assert res["outcome_unknown"] is False
            assert res["removed"] == 0
            assert "run_late_commit" not in orch._artifact_reclaim_leases

            # Verify tombstone is present on Sandbox
            st = await srv_mod.fs_stale_artifacts_operation_status(op_id)
            assert st["found"] is True
            assert st["status"] == "cancelled"
            assert st["tombstone"] is True

            # 2. User resumes `run_late_commit` into `running`
            orch.active_runs["run_late_commit"] = SimpleNamespace(status="running", task=None)

            # 3. Now the delayed Phase 2 commit FINALLY arrives at Sandbox with the stale active_run_ids!
            late_res = await srv_mod.fs_stale_artifacts_commit(
                srv_mod.StaleArtifactsCommitRequest(**delayed_commit_payload)
            )
            assert late_res["status"] == "cancelled"
            assert late_res["tombstone"] is True
            assert late_res["removed"] == 0
            assert "run_late_commit" in late_res["skipped_scopes"]
            assert p_late.exists(), "Late commit hitting cancel tombstone MUST NOT delete active task artifacts!"
        finally:
            store.reset_connections()

    asyncio.run(_run())

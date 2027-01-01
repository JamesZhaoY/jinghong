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
            docker_mgr = SimpleNamespace(sandbox_rpc=AsyncMock(return_value={"removed": 1}))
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
            docker_mgr.sandbox_rpc.assert_awaited_once()
            sent_body = docker_mgr.sandbox_rpc.await_args.kwargs["json_body"]
            assert set(sent_body["active_run_ids"]) == {"run_db_hitl", "run_ram_running"}

            # Fail closed on DB error: sandbox_rpc MUST NOT be called!
            docker_mgr.sandbox_rpc.reset_mock()
            monkeypatch.setattr(store, "list_active_agent_run_ids", lambda: (_ for _ in ()).throw(RuntimeError("db locked")))
            res_fail = await mon.cleanup_stale_sandbox_artifacts(max_age_sec=86400.0)
            assert res_fail.get("skipped") is True
            docker_mgr.sandbox_rpc.assert_not_awaited()
        finally:
            store.reset_connections()

    asyncio.run(_run_checks())

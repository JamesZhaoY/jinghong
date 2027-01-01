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

    # Stale symlink must never be followed or deleted
    outside = root / "outside_keep"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    (artifacts / "run_symlink").symlink_to(outside)

    removed = path_guard.cleanup_stale_artifact_dirs(
        max_age_sec=86400.0,
        active_run_ids={"run_live_job"},
        now=now,
    )
    assert removed == 1
    assert not stale_dir.exists()
    assert active_dir.exists()
    assert fresh_dir.exists()
    assert (outside / "keep.txt").is_file()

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

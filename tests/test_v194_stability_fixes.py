"""Regression tests for v1.9.4 stability fixes (all 6 review findings: 3 P1 + 3 P2)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from gateway import app as gw_app
from gateway.proxy_pool_server import LocalProxyPoolServer, SlotStateChangedError
from host.app import create_workbench_app
from host.auth import AuthManager
from host.orchestrator_models import ActiveRunState
from host.resource_monitor import ResourceLeakMonitor
from host.sandbox_fs import walk_zip_entries_nofollow
from host.state_db import HostStateStore
from tests.test_resource_leak_monitor import _FakeDockerMgr, _FakeOrchestrator, _FakePool


def test_p1_proxy_slot_ownership_no_false_positives(tmp_path: Path) -> None:
    """Random sticky session IDs, reserved slots, live run slots, and live source exec slots must not be flagged."""
    store = HostStateStore(tmp_path / "data")
    store.save_agent_run("run_done", title="Done", provider_id="p1", status="completed", messages=[], events=[])
    now = time.time()

    orch = _FakeOrchestrator()
    live_run = ActiveRunState(
        run_id="run_live",
        title="Live",
        provider_id="p1",
        status="running",
        started_at=now - 60.0,
        last_event_at=now - 5.0,
    )
    orch.active_runs = {"run_live": live_run}
    orch._session_slots = {"run_live::default": 4}  # type: ignore[attr-defined]
    orch._session_slot_owners = {"run_live::default": "run_live"}  # type: ignore[attr-defined]

    class _FakeSourceRunner:
        def __init__(self) -> None:
            class _Sess:
                exec_id = "exec_live_1"
                slot_id = 5
                status = "running"

            self._active = {"exec_live_1": _Sess()}

    docker_mgr = _FakeDockerMgr(
        slots_data=[
            # 1) Fresh slot with random hex sticky_session, age < 1s -> NOT leaked
            {"slot_id": 1, "mode": "custom_proxy", "session_id": "a3f89b120e", "owner_run_id": "", "owner_exec_id": "", "generation": 1, "active_connections": 0, "updated_at": now - 0.5},
            # 2) Reserved slot -> NOT leaked even if old
            {"slot_id": 2, "mode": "custom_proxy", "session_id": "deadbeef12", "owner_run_id": "", "owner_exec_id": "", "generation": 1, "active_connections": 0, "updated_at": now - 7200.0},
            # 3) Explicit owner_run_id for live run with random session_id -> NOT leaked
            {"slot_id": 3, "mode": "custom_proxy", "session_id": "f00ba41234", "owner_run_id": "run_live", "owner_exec_id": "", "generation": 2, "active_connections": 0, "updated_at": now - 7200.0},
            # 4) Mapped in orchestrator._session_slots for live run -> NOT leaked
            {"slot_id": 4, "mode": "custom_proxy", "session_id": "9988776655", "owner_run_id": "", "owner_exec_id": "", "generation": 3, "active_connections": 0, "updated_at": now - 7200.0},
            # 5) Owned by active source_runner execution -> NOT leaked
            {"slot_id": 5, "mode": "custom_proxy", "session_id": "1122334455", "owner_run_id": "", "owner_exec_id": "exec_live_1", "generation": 1, "active_connections": 0, "updated_at": now - 7200.0},
            # 6) Owned by ended run -> MUST be flagged
            {"slot_id": 6, "mode": "custom_proxy", "session_id": "run_done::default", "owner_run_id": "run_done", "owner_exec_id": "", "generation": 4, "active_connections": 0, "updated_at": now - 120.0},
            # 7) Unowned slot idle past TTL -> MUST be flagged
            {"slot_id": 7, "mode": "custom_proxy", "session_id": "oldhex1234", "owner_run_id": "", "owner_exec_id": "", "generation": 5, "active_connections": 0, "updated_at": now - 3600.0},
        ]
    )
    docker_mgr._reserved_slots.add(2)

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        source_runner=_FakeSourceRunner(),
        slot_idle_sec=1800.0,
    )

    rep = asyncio.run(monitor.inspect(trigger="manual", write_audit=False))
    leaked_slots = rep["categories"]["proxy_slots"]["items"]
    assert {it["slot_id"] for it in leaked_slots} == {6, 7}
    slot6 = next(it for it in leaked_slots if it["slot_id"] == 6)
    assert slot6["generation"] == 4
    assert slot6["reason"] == "ended_run_unreleased_slot"

    # Transient DB error must classify run as unknown (NOT terminal/missing)
    def _boom(_rid: str) -> None:
        raise RuntimeError("sqlite busy")

    store.get_agent_run_meta = _boom  # type: ignore[method-assign]
    status, is_term = monitor._resolve_run_lifecycle("run_db_err", {})
    assert status == "unknown" and is_term is False


def test_p1_default_browser_and_starting_browser_not_misclassified(tmp_path: Path) -> None:
    """default::default and starting/busy/in-flight/initializing browsers must not be flagged."""
    store = HostStateStore(tmp_path / "data")
    store.save_agent_run("run_done", title="Done", provider_id="p1", status="completed", messages=[], events=[])
    now = time.time()

    orch = _FakeOrchestrator()
    orch.active_runs = {
        "run_a": ActiveRunState(
            run_id="run_a",
            title="Active",
            provider_id="p1",
            status="running",
            started_at=now - 30.0,
            last_event_at=now - 2.0,
        )
    }

    docker_mgr = _FakeDockerMgr(
        sandbox_data={
            "python_procs": [],
            "source_exec_procs": [],
            "rea": {"mcp": {"running": False}, "env_procs": []},
            "browser_sessions": {
                # 1) Normalized default manual browser idle 500s -> NOT leaked
                "default::default": {
                    "running": True,
                    "run_id": "default",
                    "engine": "firefox",
                    "display": ":99",
                    "vnc_port": 5900,
                    "lifecycle_state": "running",
                    "generation": 1,
                    "last_active_at": now - 500.0,
                },
                # 2) Initializing browser for active run (not running yet, vnc_port allocated) -> NOT leaked
                "run_a::new": {
                    "running": False,
                    "run_id": "run_a",
                    "engine": "chrome",
                    "display": ":100",
                    "vnc_port": 5901,
                    "lifecycle_state": "starting",
                    "generation": 1,
                    "last_active_at": now - 5.0,
                },
                # 3) Active run with VNC port and running=False (no lifecycle_state field) -> NOT leaked
                "run_a::b2": {
                    "running": False,
                    "run_id": "run_a",
                    "engine": "chrome",
                    "display": ":101",
                    "vnc_port": 5902,
                    "last_active_at": now - 5.0,
                },
                # 4) Ended run browser with in-flight action -> NOT leaked
                "run_done::busy": {
                    "running": True,
                    "run_id": "run_done",
                    "engine": "chrome",
                    "display": ":102",
                    "vnc_port": 5903,
                    "in_flight_actions": 1,
                    "generation": 2,
                    "last_active_at": now - 500.0,
                },
                # 5) Ended run VNC within grace period -> NOT leaked
                "run_done::grace": {
                    "running": False,
                    "run_id": "run_done",
                    "engine": "firefox",
                    "display": ":103",
                    "vnc_port": 5904,
                    "lifecycle_state": "closed",
                    "generation": 1,
                    "last_active_at": now - 10.0,
                },
                # 6) Ended run browser past grace -> MUST be flagged
                "run_done::orphan": {
                    "running": True,
                    "run_id": "run_done",
                    "engine": "chrome",
                    "display": ":104",
                    "vnc_port": 5905,
                    "lifecycle_state": "running",
                    "generation": 3,
                    "last_active_at": now - 300.0,
                },
            },
            "http_pool": {"total": 0, "open": 0, "idle_stale": 0},
        }
    )

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        orphan_browser_grace_sec=60.0,
    )

    rep = asyncio.run(monitor.inspect(trigger="manual", write_audit=False))
    items = rep["categories"]["browser_sessions"]["items"]
    assert [it["session_key"] for it in items] == ["run_done::orphan"]
    assert items[0]["generation"] == 3


def test_p1_reclaim_skips_recovered_run_and_reassigned_slot(tmp_path: Path) -> None:
    """Reclaim must re-verify run state and slot generation before mutating, skipping changed resources."""
    store = HostStateStore(tmp_path / "data")
    store.save_agent_run("run_done", title="Done", provider_id="p1", status="completed", messages=[], events=[])
    now = time.time()

    orch = _FakeOrchestrator()
    stalled_run = ActiveRunState(
        run_id="run_recovering",
        title="Recovering run",
        provider_id="p1",
        status="running",
        started_at=now - 2000.0,
        last_event_at=now - 1500.0,
    )
    orch.active_runs = {"run_recovering": stalled_run}

    class _RacingDockerMgr(_FakeDockerMgr):
        async def gateway_request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            clean = path.lstrip("/")
            if method.upper() == "POST" and clean == "slots/2/release":
                # Simulate race: while slot release runs, stalled_run recovers to waiting_for_human
                # AND slot 2 generation changed on gateway -> 409 Conflict!
                stalled_run.status = "waiting_for_human"
                stalled_run.last_event_at = time.time()
                body = kwargs.get("json_body") or {}
                assert body.get("expected_generation") == 7
                raise RuntimeError("Gateway/Sandbox error (409): Slot 2 generation changed (7 -> 8)")
            return await super().gateway_request(method, path, **kwargs)

    docker_mgr = _RacingDockerMgr(
        slots_data=[
            {
                "slot_id": 2,
                "mode": "custom_proxy",
                "session_id": "run_done::default",
                "owner_run_id": "run_done",
                "owner_exec_id": "",
                "generation": 7,
                "active_connections": 0,
                "updated_at": now - 300.0,
            }
        ]
    )

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        stalled_run_sec=900.0,
    )

    res = asyncio.run(monitor.reclaim(targets=["proxy_slots", "stalled_runs"], dry_run=False))
    assert res["ok"] is True
    assert res["errors"] == []
    assert orch.stopped_run_ids == []
    assert stalled_run.status == "waiting_for_human"
    assert res["skipped_state_changed"]["proxy_slots"] == [2]
    assert res["skipped_state_changed"]["stalled_runs"] == ["run_recovering"]


def test_p1_gateway_conditional_slot_release_409() -> None:
    """Gateway release_slot rejects stale generation/session_id with 409 without dropping reassigned slot."""
    pool = LocalProxyPoolServer(slot_count=4)
    slot = pool.configure_slot(
        1,
        mode="direct_egress",
        session_id="run_a::default",
        owner_run_id="run_a",
    )
    gen_a = slot.generation
    assert slot.to_public_dict()["generation"] == gen_a
    assert slot.to_public_dict()["owner_run_id"] == "run_a"

    # Reassign slot 1 to run_b -> generation increments
    slot_b = pool.configure_slot(
        1,
        mode="direct_egress",
        session_id="run_b::default",
        owner_run_id="run_b",
    )
    assert slot_b.generation > gen_a

    # Conditional release with stale generation raises SlotStateChangedError and preserves slot_b
    with pytest.raises(SlotStateChangedError):
        pool.release_slot_with_stats(1, expected_generation=gen_a, expected_owner_run_id="run_a")
    assert pool.slots[1].mode == "direct_egress"
    assert pool.slots[1].owner_run_id == "run_b"

    # Verify HTTP 409 via gateway FastAPI route
    orig_pool = gw_app.proxy_pool
    gw_app.proxy_pool = pool
    try:
        headers = {"X-Workbench-Token": gw_app.INTERNAL_TOKEN}
        with TestClient(gw_app.app) as client:
            r409 = client.post(
                "/slots/1/release",
                headers=headers,
                json={"expected_generation": gen_a, "expected_owner_run_id": "run_a"},
            )
            assert r409.status_code == 409
            assert pool.slots[1].owner_run_id == "run_b"

            r200 = client.post(
                "/slots/1/release",
                headers=headers,
                json={"expected_generation": slot_b.generation, "expected_owner_run_id": "run_b"},
            )
            assert r200.status_code == 200
            assert pool.slots[1].mode == "disabled"
    finally:
        gw_app.proxy_pool = orig_pool


def test_p2_chinese_filename_download_rfc5987_and_no_fd_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Downloading Chinese filenames returns HTTP 200 with RFC 5987 header and leaks 0 FDs."""
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data")
    sbx_root: Path = app.state.store.sandbox_root
    (sbx_root / "workspace").mkdir(parents=True, exist_ok=True)
    (sbx_root / "workspace" / "ok.txt").write_text("hello ascii", encoding="utf-8")
    cn_name = "测试报告_2026.txt"
    (sbx_root / "workspace" / cn_name).write_text("你好中文内容", encoding="utf-8")

    def _open_fd_count() -> int:
        fd_dir = Path("/dev/fd") if Path("/dev/fd").exists() else Path("/proc/self/fd")
        return len(list(fd_dir.iterdir()))

    with TestClient(app) as client:
        r_ascii = client.get("/api/sandbox/fs/download", params={"path": "/sandbox/workspace/ok.txt"})
        assert r_ascii.status_code == 200
        assert r_ascii.text == "hello ascii"

        before_fds = _open_fd_count()
        for _ in range(3):
            r_cn = client.get("/api/sandbox/fs/download", params={"path": f"/sandbox/workspace/{cn_name}"})
            assert r_cn.status_code == 200
            assert r_cn.text == "你好中文内容"
            cd = r_cn.headers.get("content-disposition", "")
            assert f"filename*=UTF-8''{quote(cn_name, safe='')}" in cd
            # Header must be pure Latin-1 / ASCII
            cd.encode("latin-1")
        after_fds = _open_fd_count()
        assert after_fds <= before_fds + 1


def test_p2_large_dir_zip_and_size_under_low_fd_limit(tmp_path: Path) -> None:
    """Lazy DFS walk handles 80 sibling dirs cleanly even with RLIMIT_NOFILE=32, and reports errors."""
    sbx = tmp_path / "sandbox"
    big = sbx / "workspace" / "many_dirs"
    big.mkdir(parents=True)
    expected_bytes = 0
    for i in range(80):
        d = big / f"dir_{i:03d}"
        d.mkdir()
        payload = f"file-content-{i:03d}\n".encode("utf-8")
        (d / "data.txt").write_bytes(payload)
        expected_bytes += len(payload)

    # Run inside an isolated subprocess with tight RLIMIT_NOFILE=32 (matching the review repro)
    repo_root = str(Path(__file__).resolve().parents[1])
    code = f"""
import os, resource, sys
sys.path.insert(0, {repo_root!r})
from pathlib import Path
from host.sandbox_fs import open_sandbox_dir_fd, _dir_size_nofollow, walk_zip_entries_nofollow

soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (32, hard))

root = Path({str(sbx)!r})
dfd = open_sandbox_dir_fd(root, ["workspace", "many_dirs"])
try:
    size = _dir_size_nofollow(dfd)
finally:
    os.close(dfd)

count = 0
errs = []
for arc, fd, sz in walk_zip_entries_nofollow(root, ["workspace", "many_dirs"], "many_dirs", on_error=lambda *a: errs.append(a)):
    os.close(fd)
    count += 1
print(f"{{count}},{{size}},{{len(errs)}}")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    count_str, size_str, err_str = proc.stdout.strip().splitlines()[-1].split(",")
    assert int(count_str) == 80
    assert int(size_str) == expected_bytes
    assert int(err_str) == 0

    # Also verify on_error callback reports unreadable directories instead of silently dropping them
    unreadable = big / "dir_000"
    errors_seen: list[tuple[str, str, int]] = []
    if os.geteuid() != 0:
        unreadable.chmod(0o000)
        try:
            for _arc, fd, _sz in walk_zip_entries_nofollow(
                sbx,
                ["workspace", "many_dirs"],
                "many_dirs",
                on_error=lambda p, r, s: errors_seen.append((p, r, s)),
            ):
                os.close(fd)
            assert any("dir_000" in p for p, _r, _s in errors_seen)
        finally:
            unreadable.chmod(0o755)


def test_p2_compose_admin_env_passthrough_and_password_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compose.yaml passes JINGHONG_ADMIN_USERNAME/PASSWORD and AuthManager validates bootstrap password."""
    compose_txt = (Path(__file__).resolve().parents[1] / "compose.yaml").read_text(encoding="utf-8")
    assert "JINGHONG_ADMIN_USERNAME" in compose_txt
    assert "JINGHONG_ADMIN_PASSWORD" in compose_txt

    # Weak bootstrap password (<8 chars) must be rejected
    monkeypatch.setenv("JINGHONG_ADMIN_USERNAME", "ops")
    monkeypatch.setenv("JINGHONG_ADMIN_PASSWORD", "short")
    store_weak = HostStateStore(tmp_path / "weak")
    with pytest.raises(ValueError, match="密码至少需要"):
        AuthManager(store_weak)

    # Strong bootstrap password initializes the account cleanly
    monkeypatch.setenv("JINGHONG_ADMIN_PASSWORD", "StrongPass123!")
    store_ok = HostStateStore(tmp_path / "ok")
    auth = AuthManager(store_ok)
    assert auth.has_account() is True
    assert auth.username() == "ops"
    assert auth.check_login("ops", "StrongPass123!", "test-client") is True

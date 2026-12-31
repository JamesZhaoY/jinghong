"""Regression tests for v1.9.4 round-2 review fixes (all 8 findings: 4 P1 + 3 P2 + 1 P3)."""

from __future__ import annotations

import asyncio
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gateway import app as gw_app
from gateway.proxy_pool_server import LocalProxyPoolServer, SlotStateChangedError
from host.agent_orchestrator import AgentOrchestrator
from host.app import create_workbench_app
from host.orchestrator_models import ActiveRunState
from host.resource_monitor import ResourceLeakMonitor
from host.sandbox_fs import safe_list_sandbox
from host.state_db import HostStateStore
from tests.test_resource_leak_monitor import _FakeDockerMgr, _FakeOrchestrator, _FakePool


def _import_sandbox_modules(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Import sandbox browser/server modules cleanly on host venvs without camoucat/playwright/patchright."""
    for mod_name, attrs in (
        ("camoucat", {"__path__": []}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda *a, **kw: {}}),
        ("camoucat.pkgman", {"camoucat_path": lambda *a, **kw: ""}),
        ("playwright", {"__path__": []}),
        (
            "playwright.async_api",
            {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object, "Frame": object, "Locator": object},
        ),
        ("patchright", {"__path__": []}),
        ("patchright.async_api", {"async_playwright": None}),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)
    import sandbox.camoucat_driver as camoucat_driver
    import sandbox.chrome_driver as chrome_driver
    import sandbox.path_guard as pg
    from sandbox import server as sandbox_server

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(camoucat_driver, "SANDBOX_ROOT", tmp_path)
    return camoucat_driver, chrome_driver, sandbox_server


def test_p1_1_reclaim_preview_snapshot_prevents_preview_a_execute_b(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1 #1: Confirming with preview_id ONLY touches previewed items (A); recovered A is skipped and newly stalled B is untouched.

    Also verifies HTTP 409 when a preview_id is expired or reused.
    """
    store = HostStateStore(tmp_path / "data")
    now = time.time()

    orch = _FakeOrchestrator()
    # At T1 (preview): run_a is stalled (>900s), run_b is healthy (10s).
    run_a = ActiveRunState(
        run_id="run_a",
        title="Run A",
        provider_id="p1",
        status="running",
        execution_id="exec_a1",
        started_at=now - 1200.0,
        last_event_at=now - 1000.0,
    )
    run_b = ActiveRunState(
        run_id="run_b",
        title="Run B",
        provider_id="p1",
        status="running",
        execution_id="exec_b1",
        started_at=now - 1200.0,
        last_event_at=now - 10.0,
    )
    orch.active_runs = {"run_a": run_a, "run_b": run_b}

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=_FakeDockerMgr(),
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        stalled_run_sec=900.0,
    )

    # T1: Preview flags ONLY run_a
    preview = asyncio.run(monitor.reclaim(targets=["stalled_runs"], dry_run=True))
    preview_id = preview["preview_id"]
    assert preview_id
    assert preview["expires_at"] > now
    assert [it["run_id"] for it in preview["reclaimed"]["stalled_runs"]["items"]] == ["run_a"]

    # T2 & T3: Before confirmation, run_a recovers with new event, while run_b becomes stalled!
    run_a.last_event_at = time.time()
    run_b.last_event_at = now - 1000.0

    # T4: Confirm with preview_id -> run_a skipped, run_b MUST NOT be stopped!
    res = asyncio.run(monitor.reclaim(targets=["stalled_runs"], dry_run=False, preview_id=preview_id))
    assert orch.stopped_run_ids == []
    assert res["reclaimed"]["stalled_runs"]["stopped"] == []
    assert res["skipped_state_changed"]["stalled_runs"] == ["run_a"]
    assert run_b.status == "running"

    # Reusing a consumed preview_id must raise LookupError
    with pytest.raises(LookupError):
        asyncio.run(monitor.reclaim(targets=["stalled_runs"], dry_run=False, preview_id=preview_id))

    # HTTP route maps expired/unknown preview_id to 409 Conflict
    monkeypatch.setenv("WORKBENCH_ENV", "development")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "web_data")
    with TestClient(app) as client:
        r = client.post(
            "/api/system/resources/reclaim",
            json={"targets": ["stalled_runs"], "dry_run": False, "preview_id": "prev_expired_or_missing"},
        )
        assert r.status_code == 409


def test_p1_2_browser_reclaim_timeout_never_falls_back_to_unguarded_close(tmp_path: Path) -> None:
    """P1 #2: Timeout/error on sandbox resources/reclaim MUST NOT fallback to unguarded POST /browser/close."""
    store = HostStateStore(tmp_path / "data")
    store.save_agent_run("run_done", title="Done", provider_id="p1", status="completed", messages=[], events=[])
    now = time.time()

    class _TimeoutDockerMgr(_FakeDockerMgr):
        def __init__(self) -> None:
            super().__init__(
                sandbox_data={
                    "python_procs": [],
                    "source_exec_procs": [],
                    "rea": {"mcp": {"running": False}, "env_procs": []},
                    "browser_sessions": {
                        "run_done::default": {
                            "session_id": "run_done::default",
                            "run_id": "run_done",
                            "running": True,
                            "lifecycle_state": "running",
                            "busy": False,
                            "instance_id": "inst_v3",
                            "generation": 3,
                            "last_active_at": now - 120.0,
                            "vnc_port": 5901,
                        },
                    },
                    "http_pool": {"total_clients": 0, "open_clients": 0, "idle_stale": 0, "closed_loop_leaks": 0},
                }
            )
            self.browser_close_calls: list[dict[str, Any]] = []

        async def sandbox_rpc(
            self,
            method: str,
            path: str,
            *,
            json_body: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None,
            timeout: float = 15.0,
        ) -> dict[str, Any]:
            clean = path.lstrip("/")
            if method.upper() == "POST" and clean == "resources/reclaim":
                raise TimeoutError("sandbox resources/reclaim timed out")
            if clean == "browser/close":
                self.browser_close_calls.append(dict(json_body or {}))
                return {"closed_sessions": []}
            return await super().sandbox_rpc(method, path, json_body=json_body, params=params, timeout=timeout)

    docker_mgr = _TimeoutDockerMgr()
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=_FakeOrchestrator(),
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        orphan_browser_grace_sec=30.0,
    )

    res = asyncio.run(monitor.reclaim(targets=["browser_sessions"], dry_run=False))
    assert docker_mgr.browser_close_calls == []
    assert res["reclaimed"]["browser_sessions"]["closed"] == []
    assert res["reclaimed"]["browser_sessions"]["closed_count"] == 0
    assert any("timed out" in e for e in res["errors"])


def test_p1_3_browser_recreation_same_generation_blocked_by_instance_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #3: Recreated browser with same session_key and generation=2 has a distinct instance_id and is NOT closed."""
    camoucat_driver, chrome_driver, _ = _import_sandbox_modules(monkeypatch, tmp_path)

    async def _run() -> None:
        pool = chrome_driver.BrowserSessionPool(max_sessions=4)
        disp1 = pool._allocate_display_for("run_a::default")
        mgr_old = camoucat_driver.CamoucatManager(display=disp1, session_id="run_a::default")
        mgr_old._generation = 2
        mgr_old._lifecycle_state = "running"
        old_instance_id = mgr_old.instance_id
        pool.sessions["run_a::default"] = mgr_old

        # Close old manager cleanly
        closed1, _ = await pool.close_session_detailed(
            "run_a::default",
            expected_instance_id=old_instance_id,
            expected_generation=2,
            flush_artifacts=False,
        )
        assert closed1 == ["run_a::default"]

        # Recreate new manager for same session_key, also reaching generation=2
        disp2 = pool._allocate_display_for("run_a::default")
        mgr_new = camoucat_driver.CamoucatManager(display=disp2, session_id="run_a::default")
        mgr_new._generation = 2
        mgr_new._lifecycle_state = "running"
        assert mgr_new.instance_id != old_instance_id
        pool.sessions["run_a::default"] = mgr_new

        # Stale reclaim request carrying old instance_id & generation=2 MUST skip mgr_new!
        closed2, details2 = await pool.close_session_detailed(
            "run_a::default",
            expected_instance_id=old_instance_id,
            expected_generation=2,
            skip_if_busy=True,
            flush_artifacts=False,
        )
        assert closed2 == []
        assert details2["skipped_state_changed"] == ["run_a::default"]
        assert pool.sessions.get("run_a::default") is mgr_new

        # Clean up new manager
        await pool.close_session_detailed("run_a::default", flush_artifacts=False)

    asyncio.run(_run())


def test_p1_4_proxy_slot_resumed_connection_rejected_and_activity_tracked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1 #4: Proxy slot with resumed active connection returns 409 on conditional release and keeps writer open;

    also verifies last_activity_at prevents active-traffic slots from being flagged as long-idle.
    """
    pool = LocalProxyPoolServer(slot_count=3)
    slot = pool.configure_slot(
        1,
        mode="custom_proxy",
        upstream_url="http://127.0.0.1:8888",
        session_id="manual_sess_1",
        owner_run_id="",
    )
    seq_at_inspect = slot.activity_seq
    gen_at_inspect = slot.generation
    assert slot.last_activity_at > 0

    class _FakeWriter:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    fake_writer = _FakeWriter()
    # Simulate a new connection arriving on slot 1 after idle inspection (same generation & owner!)
    slot.active_connections += 1
    slot.activity_seq += 1
    slot.last_activity_at = time.time()
    pool._slot_writers[1].add(fake_writer)  # type: ignore[arg-type]

    # Direct conditional release with inspected activity_seq + require_idle=True MUST fail without closing writer!
    with pytest.raises(SlotStateChangedError):
        pool.release_slot_with_stats(
            1,
            expected_generation=gen_at_inspect,
            expected_session_id="manual_sess_1",
            expected_activity_seq=seq_at_inspect,
            require_idle=True,
        )
    assert fake_writer.closed is False
    assert pool.slots[1].mode == "custom_proxy"
    assert pool.slots[1].active_connections == 1

    # Even with matching activity_seq, require_idle=True MUST reject while active_connections > 0
    with pytest.raises(SlotStateChangedError):
        pool.release_slot_with_stats(
            1,
            expected_generation=gen_at_inspect,
            expected_activity_seq=slot.activity_seq,
            require_idle=True,
        )
    assert fake_writer.closed is False

    # HTTP route POST /slots/1/release returns 409 Conflict
    monkeypatch.setattr(gw_app, "proxy_pool", pool)
    headers = {"X-Workbench-Token": gw_app.INTERNAL_TOKEN}
    with TestClient(gw_app.app) as client:
        r_conflict = client.post(
            "/slots/1/release",
            headers=headers,
            json={
                "expected_generation": gen_at_inspect,
                "expected_activity_seq": seq_at_inspect,
                "require_idle": True,
            },
        )
        assert r_conflict.status_code == 409
        assert fake_writer.closed is False

        # Once connection finishes and seq matches, conditional release succeeds
        pool._slot_writers[1].discard(fake_writer)  # type: ignore[arg-type]
        slot.active_connections = 0
        slot.activity_seq += 1
        r_ok = client.post(
            "/slots/1/release",
            headers=headers,
            json={
                "expected_generation": gen_at_inspect,
                "expected_activity_seq": slot.activity_seq,
                "require_idle": True,
            },
        )
        assert r_ok.status_code == 200
        assert pool.slots[1].mode == "disabled"

    # ResourceLeakMonitor uses max(last_activity_at, updated_at) for idle calculation:
    # A slot configured 2 hours ago that had traffic 10s ago MUST NOT be flagged as idle!
    now = time.time()
    store = HostStateStore(tmp_path / "data")
    docker_mgr = _FakeDockerMgr(
        slots_data=[
            {
                "slot_id": 2,
                "mode": "custom_proxy",
                "session_id": "recent_traffic_slot",
                "owner_run_id": "",
                "owner_exec_id": "",
                "generation": 1,
                "activity_seq": 42,
                "active_connections": 0,
                "updated_at": now - 7200.0,
                "last_activity_at": now - 10.0,
            },
        ]
    )
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=_FakeOrchestrator(),
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        slot_idle_sec=1800.0,
    )
    rep = asyncio.run(monitor.inspect(trigger="manual", write_audit=False))
    assert rep["categories"]["proxy_slots"]["leaked_count"] == 0


def test_p2_5_batch_browser_reclaim_checks_inflight_live_per_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 #5: In batch browser reclaim, if run_b starts an in-flight action while run_a is closing, run_b MUST be skipped."""
    camoucat_driver, chrome_driver, sandbox_server = _import_sandbox_modules(monkeypatch, tmp_path)

    async def _run() -> None:
        pool = chrome_driver.BrowserSessionPool(max_sessions=4)
        disp_a = pool._allocate_display_for("run_a::default")
        disp_b = pool._allocate_display_for("run_b::default")
        mgr_a = camoucat_driver.CamoucatManager(display=disp_a, session_id="run_a::default")
        mgr_b = camoucat_driver.CamoucatManager(display=disp_b, session_id="run_b::default")
        mgr_a._lifecycle_state = "running"
        mgr_b._lifecycle_state = "running"
        pool.sessions["run_a::default"] = mgr_a
        pool.sessions["run_b::default"] = mgr_b

        in_flight_counts: dict[str, int] = {}

        orig_close_a = mgr_a.close

        async def _slow_close_a(*args: Any, **kwargs: Any) -> dict[str, Any]:
            # While run_a is closing, run_b begins an in-flight browser action!
            in_flight_counts["run_b::default"] = 1
            await asyncio.sleep(0)
            return await orig_close_a(*args, **kwargs)

        mgr_a.close = _slow_close_a  # type: ignore[method-assign]

        monkeypatch.setattr(sandbox_server, "camoucat_pool", pool)
        monkeypatch.setattr(sandbox_server, "_count_in_flight_actions_by_session", lambda: dict(in_flight_counts))

        req = sandbox_server.SandboxResourceReclaimRequest(
            close_browser_targets=[
                sandbox_server.SandboxBrowserCloseTarget(
                    session_key="run_a::default",
                    expected_instance_id=mgr_a.instance_id,
                    expected_generation=mgr_a._generation,
                ),
                sandbox_server.SandboxBrowserCloseTarget(
                    session_key="run_b::default",
                    expected_instance_id=mgr_b.instance_id,
                    expected_generation=mgr_b._generation,
                ),
            ]
        )
        res = await sandbox_server.reclaim_sandbox_resources(req)
        assert res["browser_sessions"]["closed"] == ["run_a::default"]
        assert res["browser_sessions"]["skipped_state_changed"] == ["run_b::default"]
        assert "run_b::default" in pool.sessions

        await pool.close_session_detailed("run_b::default", flush_artifacts=False)

    asyncio.run(_run())


def test_p2_6_browser_launch_failure_marks_failed_and_stuck_starting_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 #6: Launch failure transitions lifecycle_state to 'failed' (with failed_at/last_error & display stop),

    and ResourceLeakMonitor flags both 'failed' and stuck-'starting' browsers.
    """
    camoucat_driver, _, _ = _import_sandbox_modules(monkeypatch, tmp_path)
    # 1. Verify CamoucatManager starts in 'created' and transitions to 'failed' on runtime-not-installed
    disp = camoucat_driver._SessionDisplay(115, 5916, managed=True)
    stop_called = {"n": 0}

    async def _fake_stop() -> None:
        stop_called["n"] += 1

    disp.stop = _fake_stop  # type: ignore[method-assign]
    mgr = camoucat_driver.CamoucatManager(display=disp, session_id="run_fail::default")
    assert mgr.status()["lifecycle_state"] == "created"
    gen_init = mgr._generation

    monkeypatch.setattr(camoucat_driver, "get_camoucat_runtime_info", lambda: {"installed": False, "version": ""})
    with pytest.raises(RuntimeError, match="尚未初始化"):
        asyncio.run(mgr.start_or_reset_session(task_id="run_fail", browser_id="default"))

    st = mgr.status()
    assert st["lifecycle_state"] == "failed"
    assert st["failed_at"] > 0
    assert "尚未初始化" in st["last_error"]
    assert st["generation"] > gen_init
    assert stop_called["n"] == 1

    # 2. ResourceLeakMonitor flags both failed and stuck-starting sessions
    now = time.time()
    store = HostStateStore(tmp_path / "data")
    orch = _FakeOrchestrator()
    orch.active_runs = {
        "run_live": ActiveRunState(
            run_id="run_live",
            title="Live",
            provider_id="p1",
            status="running",
            started_at=now - 300.0,
            last_event_at=now - 5.0,
        )
    }
    docker_mgr = _FakeDockerMgr(
        sandbox_data={
            "python_procs": [],
            "source_exec_procs": [],
            "rea": {"mcp": {"running": False}, "env_procs": []},
            "browser_sessions": {
                "run_live::fail": {
                    "session_id": "run_live::fail",
                    "run_id": "run_live",
                    "running": False,
                    "lifecycle_state": "failed",
                    "failed_at": now - 60.0,
                    "last_error": "runtime missing",
                    "busy": False,
                    "instance_id": "inst_fail",
                    "generation": 2,
                    "last_active_at": now - 60.0,
                    "vnc_port": 5902,
                },
                "run_live::stuck": {
                    "session_id": "run_live::stuck",
                    "run_id": "run_live",
                    "running": False,
                    "lifecycle_state": "starting",
                    "starting_since": now - 300.0,
                    "busy": False,
                    "instance_id": "inst_stuck",
                    "generation": 2,
                    "last_active_at": now - 300.0,
                    "vnc_port": 5903,
                },
                "run_live::fresh_starting": {
                    "session_id": "run_live::fresh_starting",
                    "run_id": "run_live",
                    "running": False,
                    "lifecycle_state": "starting",
                    "starting_since": now - 10.0,
                    "busy": True,
                    "instance_id": "inst_ok",
                    "generation": 2,
                    "last_active_at": now - 10.0,
                    "vnc_port": 5904,
                },
            },
            "http_pool": {"total_clients": 0, "open_clients": 0, "idle_stale": 0, "closed_loop_leaks": 0},
        }
    )
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        browser_starting_timeout_sec=120.0,
        orphan_browser_grace_sec=30.0,
    )
    rep = asyncio.run(monitor.inspect(trigger="manual", write_audit=False))
    by_key = {it["session_key"]: it for it in rep["categories"]["browser_sessions"]["items"]}
    assert set(by_key.keys()) == {"run_live::fail", "run_live::stuck"}
    assert by_key["run_live::fail"]["reason"] == "browser_start_failed"
    assert by_key["run_live::stuck"]["reason"] == "stuck_starting_browser"


def test_p2_7_legacy_double_underscore_run_id_and_protocol_slot_ownership(tmp_path: Path) -> None:
    """P2 #7: Bare run IDs containing '__' (e.g. 'run_legacy__case1') are NOT mis-split into 'run_legacy',

    and _allocate_slot_compat forwards owner_run_id and session_key when supported.
    """
    store = HostStateStore(tmp_path / "data")
    now = time.time()
    orch = _FakeOrchestrator()
    orch.active_runs = {
        "run_legacy__case1": ActiveRunState(
            run_id="run_legacy__case1",
            title="Legacy Run",
            provider_id="p1",
            status="running",
            started_at=now - 60.0,
            last_event_at=now - 5.0,
        )
    }

    docker_mgr = _FakeDockerMgr(
        slots_data=[
            # Active legacy run whose bare ID contains '__' and has no explicit owner_run_id -> NOT leaked!
            {
                "slot_id": 1,
                "mode": "custom_proxy",
                "session_id": "run_legacy__case1",
                "owner_run_id": "",
                "owner_exec_id": "",
                "generation": 1,
                "activity_seq": 1,
                "active_connections": 0,
                "updated_at": now - 1.0,
                "last_activity_at": now - 1.0,
            },
            # Unknown opaque token containing '__' (not a known run) and fresh -> observation only, NOT leaked!
            {
                "slot_id": 2,
                "mode": "custom_proxy",
                "session_id": "custom__opaque_token",
                "owner_run_id": "",
                "owner_exec_id": "",
                "generation": 1,
                "activity_seq": 1,
                "active_connections": 0,
                "updated_at": now - 5.0,
                "last_activity_at": now - 5.0,
            },
        ]
    )
    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=_FakePool("llm"),
        mail_gw=_FakePool("mail"),
        remote_approval=object(),
        slot_idle_sec=1800.0,
    )
    rep = asyncio.run(monitor.inspect(trigger="manual", write_audit=False))
    assert rep["categories"]["proxy_slots"]["leaked_count"] == 0

    # Verify _allocate_slot_compat forwards owner_run_id and session_key when allocator supports them,
    # and safely omits them for minimal legacy mocks.
    captured_full: list[dict[str, Any]] = []

    async def _full_alloc(
        *,
        slot_id: int,
        proxy_id: str = "",
        probe_geoip: bool = False,
        owner_run_id: str = "",
        session_key: str = "",
    ) -> dict[str, Any]:
        captured_full.append(
            {"slot_id": slot_id, "owner_run_id": owner_run_id, "session_key": session_key}
        )
        return {"slot": {"slot_id": slot_id}}

    captured_min: list[dict[str, Any]] = []

    async def _min_alloc(*, slot_id: int, proxy_id: str = "", probe_geoip: bool = False) -> dict[str, Any]:
        captured_min.append({"slot_id": slot_id})
        return {"slot": {"slot_id": slot_id}}

    fake_self_full = types.SimpleNamespace(
        docker_mgr=types.SimpleNamespace(allocate_working_slot=_full_alloc)
    )
    asyncio.run(
        AgentOrchestrator._allocate_slot_compat(
            fake_self_full,  # type: ignore[arg-type]
            slot_id=3,
            probe_geoip=False,
            owner_run_id="run_proto_1",
            session_key="run_proto_1::default",
        )
    )
    assert captured_full == [{"slot_id": 3, "owner_run_id": "run_proto_1", "session_key": "run_proto_1::default"}]

    fake_self_min = types.SimpleNamespace(
        docker_mgr=types.SimpleNamespace(allocate_working_slot=_min_alloc)
    )
    asyncio.run(
        AgentOrchestrator._allocate_slot_compat(
            fake_self_min,  # type: ignore[arg-type]
            slot_id=4,
            probe_geoip=False,
            owner_run_id="run_proto_2",
            session_key="run_proto_2::default",
        )
    )
    assert captured_min == [{"slot_id": 4}]


def test_p3_8_deep_directory_size_reports_truncation_flags(tmp_path: Path) -> None:
    """P3 #8: Directories exceeding max_depth=64 expose size_truncated=True and size_complete=False."""
    root = tmp_path / "sandbox_root"
    root.mkdir()

    # Shallow directory -> complete size
    shallow = root / "shallow_dir"
    shallow.mkdir()
    (shallow / "ok.txt").write_bytes(b"hello")

    # 66-level nested directory -> hits max_depth=64
    deep = root / "deep_dir"
    cur = deep
    for i in range(66):
        cur = cur / f"d{i}"
        cur.mkdir(parents=True, exist_ok=True)
    (cur / "leaf.bin").write_bytes(b"12345")

    listing = safe_list_sandbox(root, [])
    entries = {e["name"]: e for e in listing["entries"]}

    assert entries["shallow_dir"]["size"] == 5
    assert entries["shallow_dir"]["size_complete"] is True
    assert entries["shallow_dir"]["size_truncated"] is False

    assert entries["deep_dir"]["size"] == 0
    assert entries["deep_dir"]["size_complete"] is False
    assert entries["deep_dir"]["size_truncated"] is True

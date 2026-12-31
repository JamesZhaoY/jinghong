"""Automated tests for background resource leak detection, health reporting, audit logging, and reclamation."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from host.cf_temp_email import CfTempEmailClient
from host.docker_manager import DockerSandboxManager, _PooledGatewayClient
from host.llm_gateway import UnifiedLLMGateway, _PooledHttpEntry
from host.maildesk_bridge import MaildeskScopedGateway
from host.orchestrator_models import ActiveRunState
from host.remote_approval import RemoteApprovalManager
from host.resource_monitor import ResourceLeakMonitor
from host.state_db import HostStateStore
from host import yescaptcha
from sandbox import code_runner
from sandbox.protocol_client import ProtocolHttpSessionPool, _PooledClientEntry
from sandbox.rea_client import ReaMcpClient


class _FakeDockerMgr:
    def __init__(
        self,
        *,
        sandbox_data: dict[str, Any] | None = None,
        slots_data: list[dict[str, Any]] | None = None,
        gateway_health: dict[str, Any] | None = None,
    ) -> None:
        self.sandbox_data = sandbox_data if sandbox_data is not None else {
            "python_procs": [],
            "source_exec_procs": [],
            "rea": {"mcp": {"running": False}, "env_procs": []},
            "browser_sessions": {},
            "http_pool": {"total_clients": 0, "open_clients": 0, "idle_stale": 0, "closed_loop_leaks": 0},
        }
        self.slots_data = list(slots_data or [])
        self.gateway_health = gateway_health or {
            "online": True,
            "sandbox_reachable": True,
            "active_slots": sum(1 for s in self.slots_data if s.get("mode") != "disabled"),
            "http_clients": {"novnc_open": True, "rpc_open": True, "bridge_open": True},
        }
        self._reserved_slots: set[int] = set()
        self.sandbox_reclaim_calls: list[dict[str, Any]] = []
        self.released_slots: list[int] = []
        self.health_invalidated = 0
        self.pool_idle_stale = 0
        self.pool_reclaim_calls = 0

    async def health(self, max_age: float = 0.0) -> dict[str, Any]:
        return dict(self.gateway_health)

    def invalidate_health_cache(self) -> None:
        self.health_invalidated += 1

    def http_pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        return {
            "pool": "docker_manager",
            "total": 1 if self.pool_idle_stale else 0,
            "open": 1 if self.pool_idle_stale else 0,
            "in_use": 0,
            "idle_stale": self.pool_idle_stale,
            "pending_close": 0,
            "closed_loop_leaks": 0,
        }

    async def reclaim_idle_clients(self, *, max_idle_sec: float = 600.0) -> dict[str, Any]:
        self.pool_reclaim_calls += 1
        closed = self.pool_idle_stale
        self.pool_idle_stale = 0
        return {"closed": closed, "pruned": 0}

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
        if method.upper() == "GET" and clean == "resources/inspect":
            return dict(self.sandbox_data)
        if method.upper() == "POST" and clean == "resources/reclaim":
            body = dict(json_body or {})
            self.sandbox_reclaim_calls.append(body)
            out: dict[str, Any] = {"ok": True, "subprocesses": {}, "http_pool": {}, "browser_sessions": {"closed": [], "errors": []}}
            if body.get("reclaim_subprocesses"):
                killed_py = len(self.sandbox_data.get("python_procs") or [])
                self.sandbox_data["python_procs"] = []
                killed_src = len(self.sandbox_data.get("source_exec_procs") or [])
                self.sandbox_data["source_exec_procs"] = []
                self.sandbox_data["rea"] = {"mcp": {"running": False}, "env_procs": []}
                out["subprocesses"] = {"python": {"killed": killed_py}, "source_exec": {"stopped": killed_src}, "rea": {"reset_mcp": True}}
            if body.get("reclaim_http_pool"):
                stale = int((self.sandbox_data.get("http_pool") or {}).get("idle_stale") or 0)
                self.sandbox_data["http_pool"] = {"total_clients": 0, "open_clients": 0, "idle_stale": 0, "closed_loop_leaks": 0}
                out["http_pool"] = {"closed": stale, "pruned": 0}
            close_targets = list(body.get("close_browser_targets") or [])
            close_sids = list(body.get("close_browser_sessions") or [])
            for t in close_targets:
                if isinstance(t, dict) and t.get("session_key"):
                    close_sids.append(str(t["session_key"]))
            if close_sids:
                sessions = self.sandbox_data.get("browser_sessions") or {}
                closed = []
                skipped = []
                for idx, sk in enumerate(close_sids):
                    sess = sessions.get(sk)
                    if sess is None:
                        continue
                    spec = close_targets[idx] if idx < len(close_targets) and isinstance(close_targets[idx], dict) else {}
                    exp_inst = spec.get("expected_instance_id")
                    exp_gen = spec.get("expected_generation")
                    if exp_inst is not None and str(sess.get("instance_id") or "") != str(exp_inst):
                        skipped.append(sk)
                        continue
                    if exp_gen is not None and int(sess.get("generation") or 1) != int(exp_gen):
                        skipped.append(sk)
                        continue
                    sessions.pop(sk, None)
                    closed.append(sk)
                out["browser_sessions"] = {"closed": closed, "skipped_state_changed": skipped, "errors": []}
            return out
        raise RuntimeError(f"Unexpected sandbox_rpc: {method} {clean}")

    async def gateway_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        clean = path.lstrip("/")
        if method.upper() == "GET" and clean == "slots":
            return {"slots": [dict(s) for s in self.slots_data]}
        if method.upper() == "POST" and clean.startswith("slots/") and clean.endswith("/release"):
            sid = int(clean.split("/")[1])
            self.released_slots.append(sid)
            for slot in self.slots_data:
                if int(slot.get("slot_id") or 0) == sid:
                    slot["mode"] = "disabled"
                    slot["session_id"] = ""
                    slot["active_connections"] = 0
            return {"ok": True, "slot_id": sid}
        raise RuntimeError(f"Unexpected gateway_request: {method} {clean}")


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.active_runs: dict[str, ActiveRunState] = {}
        self.stopped_run_ids: list[str] = []

    async def stop_run(self, run_id: str) -> dict[str, Any]:
        self.stopped_run_ids.append(run_id)
        run = self.active_runs.get(run_id)
        if run is not None:
            run.status = "stopped"
            run.stop_requested = True
            if run.task is not None and not run.task.done():
                run.task.cancel()
        return {"run_id": run_id, "status": "stopped"}


class _FakePool:
    def __init__(self, name: str, idle_stale: int = 0) -> None:
        self.name = name
        self.idle_stale = idle_stale
        self.reclaim_calls = 0

    def http_pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        return {
            "pool": self.name,
            "total": self.idle_stale,
            "open": self.idle_stale,
            "in_use": 0,
            "idle_stale": self.idle_stale,
            "pending_close": 0,
            "closed_loop_leaks": 0,
        }

    async def reclaim_idle_clients(self, *, max_idle_sec: float = 600.0) -> dict[str, Any]:
        self.reclaim_calls += 1
        closed = self.idle_stale
        self.idle_stale = 0
        return {"closed": closed, "pruned": 0}


def _audit_rows(store: HostStateStore, category: str = "resource_monitor") -> list[dict[str, Any]]:
    with store._lock, store._connect() as conn:
        rows = conn.execute(
            "SELECT category, action, detail_json FROM audit_logs WHERE category = ? ORDER BY id ASC",
            (category,),
        ).fetchall()
    import json

    return [
        {"category": r["category"], "action": r["action"], "detail": json.loads(r["detail_json"] or "{}")}
        for r in rows
    ]


def test_monitor_detects_all_six_leak_categories_and_reclaims(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    now = time.time()

    # Persist an ended run in SQLite (no longer in active_runs)
    store.save_agent_run(
        "run_ended_db",
        title="Finished run",
        provider_id="p1",
        status="completed",
        messages=[],
        events=[],
    )

    orch = _FakeOrchestrator()
    # 1) Healthy active run (recent event) -> must NOT be flagged
    healthy_run = ActiveRunState(
        run_id="run_healthy",
        title="Healthy active",
        provider_id="p1",
        status="running",
        started_at=now - 120.0,
        last_event_at=now - 10.0,
    )
    # 2) Waiting for human run -> must NOT be flagged even if silent long
    waiting_run = ActiveRunState(
        run_id="run_waiting",
        title="Waiting HITL",
        provider_id="p1",
        status="waiting_for_human",
        started_at=now - 3600.0,
        last_event_at=now - 3600.0,
    )
    # 3) Stalled run (silent past threshold) -> MUST be flagged
    stalled_run = ActiveRunState(
        run_id="run_stalled",
        title="Stalled silently",
        provider_id="p1",
        status="running",
        started_at=now - 2000.0,
        last_event_at=now - 1500.0,
    )
    # 4) Ended in-memory run still referenced by slot/browser
    stopped_mem_run = ActiveRunState(
        run_id="run_stopped_mem",
        title="Stopped in mem",
        provider_id="p1",
        status="stopped",
        started_at=now - 500.0,
        last_event_at=now - 400.0,
    )
    orch.active_runs = {
        healthy_run.run_id: healthy_run,
        waiting_run.run_id: waiting_run,
        stalled_run.run_id: stalled_run,
        stopped_mem_run.run_id: stopped_mem_run,
    }

    docker_mgr = _FakeDockerMgr(
        sandbox_data={
            "python_procs": [
                {"kind": "python", "pid": 111, "run_id": "run_old", "session_id": "run_old", "age_sec": 1200.0, "timeout_sec": 300.0, "alive": True},
                {"kind": "python", "pid": 112, "run_id": "run_healthy", "session_id": "run_healthy", "age_sec": 25.0, "timeout_sec": 300.0, "alive": True},
            ],
            "source_exec_procs": [
                {"kind": "source_exec", "exec_id": "exec_overdue", "pid": 222, "language": "python", "status": "running", "age_sec": 1500.0, "timeout_sec": 300.0, "alive": True},
            ],
            "rea": {
                "mcp": {"running": True, "pid": 333, "busy_rpc": True, "busy_rpc_run_id": "run_old", "busy_rpc_age_sec": 1100.0, "idle_sec": 0.0},
                "env_procs": [],
            },
            "browser_sessions": {
                "default": {"running": True, "engine": "firefox", "display": ":99", "vnc_port": 5900, "last_active_at": now - 5000.0},
                "run_healthy": {"running": True, "run_id": "run_healthy", "engine": "chrome", "display": ":100", "vnc_port": 5901, "last_active_at": now - 300.0},
                "run_ended_db": {"running": True, "run_id": "run_ended_db", "engine": "chrome", "display": ":101", "vnc_port": 5902, "last_active_at": now - 300.0},
                "run_stopped_mem__b2": {"running": False, "run_id": "run_stopped_mem", "engine": "firefox", "display": ":102", "vnc_port": 5903, "last_active_at": now - 300.0},
            },
            "http_pool": {"total_clients": 2, "open_clients": 2, "idle_stale": 1, "closed_loop_leaks": 0},
        },
        slots_data=[
            # Healthy slot owned by active browser session -> NOT leaked
            {"slot_id": 1, "mode": "custom_proxy", "session_id": "run_healthy", "active_connections": 0, "updated_at": now - 3600.0},
            # Slot held by ended DB run -> LEAKED
            {"slot_id": 2, "mode": "custom_proxy", "session_id": "run_ended_db", "active_connections": 0, "updated_at": now - 120.0},
            # Unowned slot idle past slot_idle_sec -> LEAKED
            {"slot_id": 3, "mode": "direct_egress", "session_id": "", "active_connections": 0, "updated_at": now - 4000.0},
            # Disabled slot -> ignored
            {"slot_id": 4, "mode": "disabled", "session_id": "", "active_connections": 0, "updated_at": now - 9999.0},
        ],
    )
    docker_mgr.pool_idle_stale = 1
    llm_pool = _FakePool("llm_gateway", idle_stale=2)
    mail_pool = _FakePool("mail_gateway", idle_stale=1)

    remote_mgr = RemoteApprovalManager(ttl_sec=60.0)
    t_expired = remote_mgr.mint_token(event="waiting_for_human", run_id="run_x")
    t_consumed = remote_mgr.mint_token(event="waiting_for_human", run_id="run_y")
    t_active = remote_mgr.mint_token(event="waiting_for_human", run_id="run_healthy")
    # Force one expired and one consumed + one stale rate-limit bucket
    with remote_mgr._lock:
        remote_mgr._records[t_expired.split(".")[0]].expires_at = now - 120.0
        remote_mgr._records[t_consumed.split(".")[0]].consumed = True
        remote_mgr._fail_window["remote:1.2.3.4"] = [now - 600.0]
        assert t_active.split(".")[0] in remote_mgr._records

    monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orch,
        llm_gw=llm_pool,
        mail_gw=mail_pool,
        remote_approval=remote_mgr,
        subprocess_max_age_sec=900.0,
        orphan_browser_grace_sec=60.0,
        slot_idle_sec=1800.0,
        http_idle_sec=600.0,
        stalled_run_sec=900.0,
        audit_dedup_sec=1800.0,
    )

    async def _run() -> None:
        # 1) Periodic inspection detects all 6 categories & logs 1 audit row
        rep = await monitor.inspect(trigger="periodic", write_audit=True)
        assert rep["status"] == "warning"
        cats = rep["categories"]
        assert cats["subprocesses"]["leaked_count"] == 3  # python pid 111 + source_exec + rea_mcp
        assert cats["browser_sessions"]["leaked_count"] == 2  # run_ended_db + orphan vnc run_stopped_mem__b2
        assert cats["proxy_slots"]["leaked_count"] == 2  # slot 2 + slot 3
        assert cats["http_pools"]["leaked_count"] == 5  # llm(2) + docker(1) + mail(1) + sandbox(1)
        assert cats["remote_approvals"]["leaked_count"] == 3  # expired(1) + consumed(1) + stale_rl(1)
        assert cats["stalled_runs"]["leaked_count"] == 1  # run_stalled only
        assert rep["total_leaks"] == 16

        # 2) Repeating periodic inspect with same leaks is deduplicated in audit logs
        await monitor.inspect(trigger="periodic", write_audit=True)
        audits = _audit_rows(store)
        assert len(audits) == 1
        assert audits[0]["action"] == "leak_detected"
        assert audits[0]["detail"]["total_leaks"] == 16

        # 3) Dry-run reclaim previews without mutating
        dry = await monitor.reclaim(targets=["all"], dry_run=True)
        assert dry["dry_run"] is True
        assert dry["reclaimed"]["proxy_slots"]["would_reclaim"] == 2
        assert docker_mgr.released_slots == []
        assert orch.stopped_run_ids == []

        # 4) Targeted single-category reclaim only touches remote_approvals
        part = await monitor.reclaim(targets=["remote_approvals"], dry_run=False)
        assert part["ok"] is True
        assert part["reclaimed"]["remote_approvals"]["pruned_records"] == 2
        assert part["reclaimed"]["remote_approvals"]["pruned_rate_limit_keys"] == 1
        assert part["reclaimed"]["remote_approvals"]["remaining_active"] == 1
        assert part["report"]["categories"]["remote_approvals"]["leaked_count"] == 0
        # Other categories still untouched
        assert part["report"]["categories"]["proxy_slots"]["leaked_count"] == 2

        # 5) Full reclaim cleans all remaining categories cleanly
        full = await monitor.reclaim(targets=["all"], dry_run=False)
        assert full["ok"] is True
        assert set(docker_mgr.released_slots) == {2, 3}
        assert orch.stopped_run_ids == ["run_stalled"]
        assert full["report"]["total_leaks"] == 0
        assert full["report"]["status"] == "healthy"
        assert healthy_run.status == "running"
        assert waiting_run.status == "waiting_for_human"

        # 6) Next periodic inspect records leaks_cleared recovery in audit log
        rec = await monitor.inspect(trigger="periodic", write_audit=True)
        assert rec["status"] == "healthy"
        actions = [a["action"] for a in _audit_rows(store)]
        assert actions == ["leak_detected", "reclaim", "reclaim", "leaks_cleared"]

    asyncio.run(_run())


def test_http_pool_stats_and_reclaim_on_real_pools(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        old_mono = time.monotonic() - 1200.0

        # 1) UnifiedLLMGateway
        llm = UnifiedLLMGateway()
        c_stale = httpx.AsyncClient()
        c_fresh = httpx.AsyncClient()
        e_stale = _PooledHttpEntry(c_stale)
        e_stale.last_used = old_mono
        e_fresh = _PooledHttpEntry(c_fresh)
        llm._http_clients[loop] = {("p1", ""): e_stale, ("p2", ""): e_fresh}
        llm._http_pool_locks[loop] = asyncio.Lock()
        st = llm.http_pool_stats(idle_sec=600.0)
        assert st["open"] == 2 and st["idle_stale"] == 1
        rec = await llm.reclaim_idle_clients(max_idle_sec=600.0)
        assert rec["closed"] == 1
        assert c_stale.is_closed and not c_fresh.is_closed
        await llm.aclose()

        # 2) DockerSandboxManager
        dmgr = DockerSandboxManager(store)
        gw_c = httpx.AsyncClient()
        ext_c = httpx.AsyncClient()
        gw_entry = _PooledGatewayClient(gw_c)
        gw_entry.last_used = old_mono
        dmgr._http_clients[loop] = gw_entry
        dmgr._http_pool_locks[loop] = asyncio.Lock()
        dmgr._external_http_clients[loop] = ext_c
        dmgr._external_http_last_used[loop] = old_mono
        dm_st = dmgr.http_pool_stats(idle_sec=600.0)
        assert dm_st["idle_stale"] == 2
        dm_rec = await dmgr.reclaim_idle_clients(max_idle_sec=600.0)
        assert dm_rec["closed"] == 2
        assert gw_c.is_closed and ext_c.is_closed

        # 3) MaildeskScopedGateway + CfTempEmailClient
        cf = CfTempEmailClient()
        mail = MaildeskScopedGateway(store, cf_client=cf)
        mc = httpx.AsyncClient()
        cfc = httpx.AsyncClient()
        mail._http_clients[loop] = {(True, False): mc}
        mail._http_last_used[loop] = {(True, False): old_mono}
        mail._http_locks[loop] = asyncio.Lock()
        cf._pooled_clients[loop] = {False: cfc}
        cf._pool_last_used[loop] = {False: old_mono}
        cf._pool_locks[loop] = asyncio.Lock()
        m_st = mail.http_pool_stats(idle_sec=600.0)
        assert m_st["idle_stale"] == 2
        m_rec = await mail.reclaim_idle_clients(max_idle_sec=600.0)
        assert m_rec["closed"] == 2
        assert mc.is_closed and cfc.is_closed

        # 4) YesCaptcha
        yc = httpx.AsyncClient()
        yescaptcha._LOOP_HTTP_CLIENTS[loop] = yc
        yescaptcha._LOOP_HTTP_LAST_USED[loop] = old_mono
        assert yescaptcha.http_pool_stats(idle_sec=600.0)["idle_stale"] == 1
        y_rec = await yescaptcha.reclaim_idle_clients(max_idle_sec=600.0)
        assert y_rec["closed"] == 1 and yc.is_closed

        # 5) Sandbox ProtocolHttpSessionPool
        pp = ProtocolHttpSessionPool()
        pc_stale = httpx.AsyncClient()
        pc_fresh = httpx.AsyncClient()
        pe_stale = _PooledClientEntry(pc_stale, old_mono)
        pe_fresh = _PooledClientEntry(pc_fresh, time.monotonic())
        pp._clients[loop] = {
            ("run_old", ""): pe_stale,
            ("run_new", "http://127.0.0.1:9999"): pe_fresh,
        }
        pp_st = pp.pool_stats(idle_sec=600.0)
        assert pp_st["open"] == 2 and pp_st["idle_stale"] == 1
        pp_rec = await pp.reclaim_idle_clients(max_idle_sec=600.0)
        assert pp_rec["closed"] == 1
        assert pc_stale.is_closed and not pc_fresh.is_closed
        await pp.aclose_all()

    asyncio.run(_run())


def test_sandbox_subprocess_tracking_and_overdue_reclaim() -> None:
    async def _run() -> None:
        p_old = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        p_new = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        now = time.time()
        code_runner.ACTIVE_PYTHON_PROCS[p_old] = ("run_old", "run_old")
        code_runner.ACTIVE_PYTHON_PROC_META[p_old] = {
            "pid": p_old.pid,
            "session_id": "run_old",
            "run_id": "run_old",
            "script_path": "/sandbox/old.py",
            "started_at": now - 1200.0,
            "timeout_sec": 300.0,
        }
        code_runner.ACTIVE_PYTHON_PROCS[p_new] = ("run_new", "run_new")
        code_runner.ACTIVE_PYTHON_PROC_META[p_new] = {
            "pid": p_new.pid,
            "session_id": "run_new",
            "run_id": "run_new",
            "script_path": "/sandbox/new.py",
            "started_at": now - 10.0,
            "timeout_sec": 300.0,
        }
        try:
            listed = code_runner.list_active_python_subprocesses(now)
            assert len(listed) == 2
            res = await code_runner.abort_overdue_python_procs(max_age_sec=900.0, now=now)
            assert res["killed"] == 1
            assert p_old.pid in res["pids"]
            assert p_old not in code_runner.ACTIVE_PYTHON_PROCS
            assert p_new in code_runner.ACTIVE_PYTHON_PROCS
            assert p_new.returncode is None
        finally:
            await code_runner.abort_active_python_procs()

        # ReaMcpClient idle reclaim
        rea = ReaMcpClient()
        rea_proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        rea._proc = rea_proc
        rea._started_at = now - 3600.0
        rea._last_activity_at = now - 2400.0
        try:
            st = rea.subprocess_status(now)
            assert st["mcp"]["running"] is True
            assert st["mcp"]["idle_sec"] >= 2399.0
            rec = await rea.reclaim_overdue(max_age_sec=900.0, idle_ttl_sec=1800.0, now=now)
            assert rec["reset_mcp"] is True
            assert rec["mcp_reason"] == "idle_ttl_exceeded"
            assert rea._proc is None
        finally:
            await rea.stop()

    asyncio.run(_run())


def test_health_status_and_reclaim_http_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data")

    # Add an expired remote approval record so real endpoint sees a real leak and reclaims it
    rm: RemoteApprovalManager = app.state.remote_approval
    tok = rm.mint_token(event="waiting_for_human", run_id="run_api_test")
    with rm._lock:
        rm._records[tok.split(".")[0]].expires_at = time.time() - 600.0

    # Replace docker_mgr network calls on the monitor's docker_mgr with fast in-memory mocks
    fake_dm = _FakeDockerMgr()
    app.state.resource_monitor.docker_mgr = fake_dm

    with TestClient(app) as client:
        # 1) /api/health reports warning because of expired remote approval
        h = client.get("/api/health?refresh=1")
        assert h.status_code == 200
        h_data = h.json()
        assert "resources" in h_data
        assert h_data["resources"]["categories"]["remote_approvals"]["leaked_count"] == 1

        # 2) /api/system/status also exposes resources summary
        st = client.get("/api/system/status")
        assert st.status_code == 200
        assert st.json()["resources"]["categories"]["remote_approvals"]["leaked_count"] == 1

        # 3) /api/system/resources/leaks returns detailed report
        leaks = client.get("/api/system/resources/leaks?refresh=1")
        assert leaks.status_code == 200
        assert leaks.json()["categories"]["remote_approvals"]["expired_count"] == 1

        # 4) Invalid reclaim target rejected with 400
        bad = client.post("/api/system/resources/reclaim", json={"targets": ["not_a_target"]})
        assert bad.status_code == 400

        # 5) Targeted reclaim clears remote_approvals and updates health
        rec = client.post(
            "/api/system/resources/reclaim",
            json={"targets": ["remote_approvals"], "dry_run": False},
        )
        assert rec.status_code == 200
        rec_data = rec.json()
        assert rec_data["ok"] is True
        assert rec_data["reclaimed"]["remote_approvals"]["pruned_expired"] == 1
        assert rec_data["report"]["categories"]["remote_approvals"]["leaked_count"] == 0


def test_health_and_resource_endpoints_require_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        assert client.get("/api/system/resources/leaks").status_code == 401
        assert client.post("/api/system/resources/reclaim", json={"targets": ["all"]}).status_code == 401


def test_sandbox_resource_inspect_and_reclaim_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    sbx_dir = tmp_path / "sandbox"
    sbx_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SANDBOX_ROOT", str(sbx_dir))

    if "camoucat" not in sys.modules:
        fake_camoucat = types.ModuleType("camoucat")
        fake_camoucat.__path__ = []  # type: ignore[attr-defined]
        fake_async_api = types.ModuleType("camoucat.async_api")
        fake_async_api.AsyncCamoucat = object  # type: ignore[attr-defined]
        fake_browser_pin = types.ModuleType("camoucat.browser_pin")
        fake_browser_pin.load_pin = lambda *a, **kw: {}  # type: ignore[attr-defined]
        fake_pkgman = types.ModuleType("camoucat.pkgman")
        fake_pkgman.camoucat_path = lambda *a, **kw: ""  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "camoucat", fake_camoucat)
        monkeypatch.setitem(sys.modules, "camoucat.async_api", fake_async_api)
        monkeypatch.setitem(sys.modules, "camoucat.browser_pin", fake_browser_pin)
        monkeypatch.setitem(sys.modules, "camoucat.pkgman", fake_pkgman)
    if "playwright" not in sys.modules:
        fake_pw = types.ModuleType("playwright")
        fake_pw.__path__ = []  # type: ignore[attr-defined]
        fake_pw_async = types.ModuleType("playwright.async_api")
        for attr in ("Browser", "BrowserContext", "Page", "Request", "Response", "Frame", "Locator"):
            setattr(fake_pw_async, attr, object)
        monkeypatch.setitem(sys.modules, "playwright", fake_pw)
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_async)
    if "patchright" not in sys.modules:
        fake_pr = types.ModuleType("patchright")
        fake_pr.__path__ = []  # type: ignore[attr-defined]
        fake_pr_async = types.ModuleType("patchright.async_api")
        fake_pr_async.async_playwright = None  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "patchright", fake_pr)
        monkeypatch.setitem(sys.modules, "patchright.async_api", fake_pr_async)

    from sandbox import server as sbx_server

    monkeypatch.setattr(sbx_server, "SANDBOX_ROOT", sbx_dir)
    headers = {"X-Workbench-Token": sbx_server.SANDBOX_RPC_TOKEN}
    with TestClient(sbx_server.app) as client:
        r_unauth = client.get("/resources/inspect")
        assert r_unauth.status_code == 401

        r_ins = client.get("/resources/inspect", headers=headers)
        assert r_ins.status_code == 200
        data = r_ins.json()
        assert "python_procs" in data
        assert "source_exec_procs" in data
        assert "rea" in data
        assert "browser_sessions" in data
        assert "http_pool" in data

        r_rec = client.post(
            "/resources/reclaim",
            headers=headers,
            json={"reclaim_subprocesses": True, "reclaim_http_pool": True},
        )
        assert r_rec.status_code == 200
        assert r_rec.json()["ok"] is True

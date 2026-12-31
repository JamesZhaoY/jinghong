"""Regression tests for v1.9.4 round-3 review fixes (2 P1 + 1 P2)."""

from __future__ import annotations

import asyncio
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from host import yescaptcha
from host.llm_gateway import UnifiedLLMGateway, _PooledHttpEntry
from host.remote_approval import RemoteApprovalManager
from host.resource_monitor import ResourceLeakMonitor
from host.state_db import HostStateStore
from sandbox import code_runner
from sandbox.protocol_client import ProtocolHttpSessionPool, _PooledClientEntry
from sandbox.rea_client import ReaMcpClient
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
            {
                "Browser": object,
                "BrowserContext": object,
                "Page": object,
                "Request": object,
                "Response": object,
                "Frame": object,
                "Locator": object,
            },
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


class _FakeProc:
    def __init__(self, pid: int, *, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.killed = False

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def terminate(self) -> None:
        self.killed = True
        self.returncode = -15

    async def wait(self) -> int:
        return int(self.returncode or 0)


def test_p1_1_exact_snapshot_reclaim_subprocesses_http_pools_and_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #1: Preview confirmation with preview_id performs exact snapshot reclamation for:
    1. Subprocesses (new overdue PID 2 / exec_2 / rea_env_2 added after preview are NOT killed)
    2. HTTP pools (new stale client c2 / newly stale pool yescaptcha are NOT closed; reused s1 is skipped)
    3. Remote approvals (newly expired token 2 / rate-limit key 2 are NOT pruned; refreshed rl_1 is skipped)
    """
    _, _, sbx_server = _import_sandbox_modules(monkeypatch, tmp_path)
    store = HostStateStore(tmp_path / "data")

    async def _run() -> None:
        now = time.time()
        now_mono = time.monotonic()
        loop = asyncio.get_running_loop()

        # --- 1. Subprocesses setup (sandbox real structures) ---
        p1 = _FakeProc(10001)
        p2 = _FakeProc(10002)
        src_p1 = _FakeProc(20001)
        src_p2 = _FakeProc(20002)
        rea_env1 = _FakeProc(30001)
        rea_env2 = _FakeProc(30002)

        orig_py = dict(code_runner.ACTIVE_PYTHON_PROCS)
        orig_py_meta = dict(code_runner.ACTIVE_PYTHON_PROC_META)
        c1 = httpx.AsyncClient()
        c2 = httpx.AsyncClient()
        s1 = httpx.AsyncClient()
        s2 = httpx.AsyncClient()
        yc1 = httpx.AsyncClient()

        try:
            code_runner.ACTIVE_PYTHON_PROCS.clear()
            code_runner.ACTIVE_PYTHON_PROC_META.clear()
            monkeypatch.setattr(code_runner, "_kill_process_group", lambda pr: pr.kill())
            monkeypatch.setattr(code_runner, "_terminate_process_group", lambda pr: pr.terminate())

            src_mgr = code_runner.SourceExecManager()
            rea = ReaMcpClient()
            proto_pool = ProtocolHttpSessionPool()

            def _make_src_sess(eid: str, pr: _FakeProc, started_at: float) -> Any:
                return types.SimpleNamespace(
                    exec_id=eid,
                    proc=pr,
                    language="python",
                    script_path=tmp_path / f"{eid}.py",
                    status="running",
                    started_at=started_at,
                    ended_at=0.0,
                    timeout_sec=60.0,
                    exit_code=None,
                    truncated=False,
                    stop_requested=False,
                    driver_task=None,
                    workdir=tmp_path / f"wd_{eid}",
                    stream_active=False,
                )

            # At preview time T1: ONLY p1, exec_1, rea_env1 exist
            code_runner.ACTIVE_PYTHON_PROCS[p1] = ("run1::default", "run1")  # type: ignore[index]
            code_runner.ACTIVE_PYTHON_PROC_META[p1] = {"started_at": now - 2000.0, "timeout_sec": 60.0}  # type: ignore[index]
            src_mgr._sessions["exec_1"] = _make_src_sess("exec_1", src_p1, now - 2000.0)
            rea._active_env_procs[rea_env1] = "run1"  # type: ignore[index]
            rea._active_env_started[rea_env1] = now - 2000.0  # type: ignore[index]

            monkeypatch.setattr(sbx_server, "source_exec_manager", src_mgr)
            monkeypatch.setattr(sbx_server, "rea_client", rea)
            monkeypatch.setattr(sbx_server, "protocol_pool", proto_pool)
            monkeypatch.setattr("os.killpg", lambda _pid, _sig: (_ for _ in ()).throw(OSError("fallback to kill")))

            # --- 2. HTTP pools setup (real UnifiedLLMGateway, ProtocolHttpSessionPool, yescaptcha) ---
            llm_gw = UnifiedLLMGateway()
            e1 = _PooledHttpEntry(c1)
            e1.last_used = now_mono - 1200.0
            llm_gw._http_clients[loop] = {("p1", ""): e1}
            llm_gw._http_pool_locks[loop] = asyncio.Lock()

            proto_pool._clients[loop] = {
                ("run1::default", "direct"): _PooledClientEntry(client=s1, last_used=now_mono - 1200.0, in_use=0),
            }
            yescaptcha._LOOP_HTTP_CLIENTS.clear()
            yescaptcha._LOOP_HTTP_LAST_USED.clear()

            # --- 3. Remote approvals setup (real RemoteApprovalManager) ---
            appr = RemoteApprovalManager(ttl_sec=300.0)
            tok1_full = appr.mint_token(event="waiting_for_human", run_id="run1")
            tok1_id = tok1_full.split(".")[0]
            appr._records[tok1_id].expires_at = now - 60.0  # already expired at T1
            appr._fail_window["remote:1.1.1.1"] = [now - 120.0]  # already stale at T1

            # Wire monitor to live sandbox server endpoints
            class _LiveSandboxBridgeDockerMgr(_FakeDockerMgr):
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
                        idle = float((params or {}).get("http_idle_sec", 600.0))
                        return await sbx_server.inspect_sandbox_resources(http_idle_sec=idle)
                    if method.upper() == "POST" and clean == "resources/reclaim":
                        req = sbx_server.SandboxResourceReclaimRequest(**(json_body or {}))
                        return await sbx_server.reclaim_sandbox_resources(req)
                    return await super().sandbox_rpc(method, path, json_body=json_body, params=params, timeout=timeout)

            monitor = ResourceLeakMonitor(
                store=store,
                docker_mgr=_LiveSandboxBridgeDockerMgr(),
                orchestrator=_FakeOrchestrator(),
                llm_gw=llm_gw,
                mail_gw=_FakePool("mail"),
                remote_approval=appr,
                subprocess_max_age_sec=900.0,
                http_idle_sec=600.0,
            )

            # T1: Generate preview snapshot
            preview = await monitor.reclaim(
                targets=["subprocesses", "http_pools", "remote_approvals"],
                dry_run=True,
            )
            pid = preview["preview_id"]
            assert pid
            assert preview["reclaimed"]["subprocesses"]["snapshot_mode"] == "exact"
            assert preview["reclaimed"]["http_pools"]["snapshot_mode"] == "exact"
            assert preview["reclaimed"]["remote_approvals"]["snapshot_mode"] == "exact"
            assert preview["reclaimed"]["subprocesses"]["would_reclaim"] == 3

            # T2: Between preview and confirm, NEW resources appear AND some previewed ones recover!
            # Subprocesses: add overdue p2, exec_2, rea_env2
            code_runner.ACTIVE_PYTHON_PROCS[p2] = ("run2::default", "run2")  # type: ignore[index]
            code_runner.ACTIVE_PYTHON_PROC_META[p2] = {"started_at": now - 2000.0, "timeout_sec": 60.0}  # type: ignore[index]
            src_mgr._sessions["exec_2"] = _make_src_sess("exec_2", src_p2, now - 2000.0)
            rea._active_env_procs[rea_env2] = "run2"  # type: ignore[index]
            rea._active_env_started[rea_env2] = now - 2000.0  # type: ignore[index]

            # HTTP pools: add stale c2 to llm_gw, stale yc1 to yescaptcha,
            # reuse s1 in proto_pool AND add new stale s2 in proto_pool!
            e2 = _PooledHttpEntry(c2)
            e2.last_used = now_mono - 1200.0
            llm_gw._http_clients[loop][("p2", "")] = e2
            yescaptcha._LOOP_HTTP_CLIENTS[loop] = yc1
            yescaptcha._LOOP_HTTP_LAST_USED[loop] = now_mono - 1200.0
            proto_pool._clients[loop][("run1::default", "direct")].last_used = time.monotonic()  # s1 reused!
            proto_pool._clients[loop][("run2::default", "direct")] = _PooledClientEntry(
                client=s2, last_used=now_mono - 1200.0, in_use=0
            )

            # Remote approvals: add newly expired tok2 + stale rl_2; refresh rl_1!
            tok2_full = appr.mint_token(event="waiting_for_human", run_id="run2")
            tok2_id = tok2_full.split(".")[0]
            # mint_token calls _prune_unlocked, so re-inject tok1 (expired) + rl_1 (refreshed) + tok2 (expired) + rl_2 (stale)
            # Better: put tok1 back if pruned by mint_token? Let's insert tok2 directly without invoking _prune_unlocked!
            # Actually mint_token pruned tok1 because it calls _prune_unlocked! Let's verify & mint cleanly before preview or create record directly.
            assert tok2_id in appr._records
            # Re-check: mint_token above pruned tok1 and rl_1; let's test the exact scenario cleanly by inserting tok2 without pruning tok1:
            appr._records[tok1_id] = appr._records[tok2_id].__class__(
                token_id=tok1_id,
                mac_hex="aa",
                event="waiting_for_human",
                run_id="run1",
                exp_ms=int((now - 60.0) * 1000),
                created_at=now - 400.0,
                expires_at=now - 60.0,
            )
            appr._records[tok2_id].expires_at = now - 30.0
            appr._fail_window["remote:1.1.1.1"] = [time.time()]  # rl_1 became active again!
            appr._fail_window["remote:2.2.2.2"] = [now - 120.0]  # rl_2 is new stale key!

            # T3: Confirm using preview_id
            res = await monitor.reclaim(
                targets=["subprocesses", "http_pools", "remote_approvals"],
                dry_run=False,
                preview_id=pid,
            )
            assert res["ok"] is True

            # Verify subprocesses: ONLY T1 targets killed; T2 additions untouched!
            assert p1.killed is True and p1 not in code_runner.ACTIVE_PYTHON_PROCS
            assert p2.killed is False and p2 in code_runner.ACTIVE_PYTHON_PROCS
            assert src_p1.killed is True
            assert src_p2.killed is False and "exec_2" in src_mgr._sessions
            assert rea_env1.killed is True and rea_env1 not in rea._active_env_procs
            assert rea_env2.killed is False and rea_env2 in rea._active_env_procs

            # Verify HTTP pools: ONLY c1 closed; c2, yc1, reused s1, and new s2 ALL remain open!
            assert c1.is_closed is True
            assert c2.is_closed is False
            assert yc1.is_closed is False
            assert s1.is_closed is False
            assert s2.is_closed is False
            assert len(res["skipped_state_changed"].get("http_pools") or []) == 1  # s1 skipped!

            # Verify remote approvals: ONLY tok1 deleted; tok2, rl_2, and refreshed rl_1 remain!
            assert tok1_id not in appr._records
            assert tok2_id in appr._records
            assert "remote:1.1.1.1" in appr._fail_window
            assert "remote:2.2.2.2" in appr._fail_window
            assert any("1.1.1.1" in s for s in (res["skipped_state_changed"].get("remote_approvals") or []))
        finally:
            code_runner.ACTIVE_PYTHON_PROCS.clear()
            code_runner.ACTIVE_PYTHON_PROCS.update(orig_py)
            code_runner.ACTIVE_PYTHON_PROC_META.clear()
            code_runner.ACTIVE_PYTHON_PROC_META.update(orig_py_meta)
            yescaptcha._LOOP_HTTP_CLIENTS.clear()
            yescaptcha._LOOP_HTTP_LAST_USED.clear()
            for cl in (c1, c2, s1, s2, yc1):
                if not cl.is_closed:
                    await cl.aclose()

    asyncio.run(_run())


def test_p1_2_browser_action_lease_closes_pre_registration_reclaim_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #2: Concurrent resource reclaim CANNOT close a browser between route entry, manager lookup, and action start."""
    camoucat_driver, chrome_driver, sbx_server = _import_sandbox_modules(monkeypatch, tmp_path)

    async def _run() -> None:
        pool = chrome_driver.BrowserSessionPool(max_sessions=4)
        pool.set_in_flight_check(sbx_server._live_in_flight_for_session)
        disp = pool._allocate_display_for("run_race::default")
        mgr = camoucat_driver.CamoucatManager(display=disp, session_id="run_race::default")
        mgr._lifecycle_state = "running"
        mgr._page = types.SimpleNamespace(is_closed=lambda: False, url="https://example.com")  # type: ignore[assignment]
        pool.sessions["run_race::default"] = mgr
        pool._session_engine["run_race::default"] = chrome_driver.FIREFOX_ENGINE

        monkeypatch.setattr(sbx_server, "camoucat_pool", pool)

        action_started = False
        closed_before_action = False
        reclaim_result: dict[str, Any] = {}

        orig_close = mgr.close

        async def _tracked_close(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal closed_before_action
            if not action_started:
                closed_before_action = True
            return await orig_close(*args, **kwargs)

        mgr.close = _tracked_close  # type: ignore[method-assign]

        # Inject a yield point right inside pool._get_or_create_unlocked so a concurrent reclaim
        # gets every opportunity to race between lookup and action execution!
        orig_lookup = pool._get_or_create_unlocked
        lookup_entered = asyncio.Event()
        allow_lookup_finish = asyncio.Event()

        async def _slow_lookup(*args: Any, **kwargs: Any) -> Any:
            lookup_entered.set()
            await allow_lookup_finish.wait()
            return await orig_lookup(*args, **kwargs)

        pool._get_or_create_unlocked = _slow_lookup  # type: ignore[method-assign]

        async def _fake_goto(url: str, **_kw: Any) -> dict[str, Any]:
            nonlocal action_started
            # By the time goto runs, lease MUST be held and manager MUST still be in pool!
            assert mgr._active_ops >= 1
            assert pool.sessions.get("run_race::default") is mgr
            action_started = True
            await asyncio.sleep(0.01)
            return {"ok": True, "url": url}

        mgr.goto = _fake_goto  # type: ignore[method-assign]

        # Start browser_goto request concurrently with resource reclaim
        goto_task = asyncio.create_task(
            sbx_server.browser_goto(sbx_server.BrowserGotoRequest(session_id="run_race::default", url="https://example.com"))
        )
        await lookup_entered.wait()

        # Reclaim fires BEFORE lookup has even returned mgr!
        reclaim_req = sbx_server.SandboxResourceReclaimRequest(
            close_browser_targets=[
                sbx_server.SandboxBrowserCloseTarget(
                    session_key="run_race::default",
                    expected_instance_id=mgr.instance_id,
                    expected_generation=mgr._generation,
                )
            ]
        )
        reclaim_task = asyncio.create_task(sbx_server.reclaim_sandbox_resources(reclaim_req))
        await asyncio.sleep(0.02)
        allow_lookup_finish.set()

        goto_res, reclaim_result = await asyncio.gather(goto_task, reclaim_task)
        assert goto_res["ok"] is True
        assert action_started is True
        assert closed_before_action is False
        assert reclaim_result["browser_sessions"]["closed"] == []
        assert reclaim_result["browser_sessions"]["skipped_state_changed"] == ["run_race::default"]
        assert pool.sessions.get("run_race::default") is mgr
        assert mgr._active_ops == 0

        # Once action finished and lease released, reclaim CAN cleanly close the idle session!
        reclaim_after = await sbx_server.reclaim_sandbox_resources(reclaim_req)
        assert reclaim_after["browser_sessions"]["closed"] == ["run_race::default"]
        assert "run_race::default" not in pool.sessions

    asyncio.run(_run())


def test_p2_3_idle_reaper_and_max_session_eviction_protect_busy_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 #3: Idle reaper and max-session eviction MUST NOT close sessions holding leases, locks, or in-flight actions."""
    camoucat_driver, chrome_driver, _ = _import_sandbox_modules(monkeypatch, tmp_path)

    async def _exercise_pool(pool: Any, *, is_browser_pool: bool) -> None:
        now = time.time()
        in_flight: dict[str, int] = {"busy_inflight::default": 1}
        pool.set_in_flight_check(lambda sk: in_flight.get(sk, 0))

        def _add_stale_mgr(sk: str, age: float) -> Any:
            disp = pool._allocate_display_for(sk)
            m = camoucat_driver.CamoucatManager(display=disp, session_id=sk)
            m._lifecycle_state = "running"
            m.last_active_at = now - age
            pool.sessions[sk] = m
            if is_browser_pool:
                pool._session_engine[sk] = chrome_driver.FIREFOX_ENGINE
            return m

        m_leased = _add_stale_mgr("busy_leased::default", 3600.0)
        m_locked = _add_stale_mgr("busy_locked::default", 3600.0)
        m_inflight = _add_stale_mgr("busy_inflight::default", 3600.0)
        _add_stale_mgr("truly_idle::default", 3600.0)

        # Hold lease on m_leased AND _op_lock on m_locked while idle reaper runs
        async with pool.acquire_session("busy_leased::default", create=False) as leased_mgr:
            assert leased_mgr is m_leased
            m_leased.last_active_at = now - 3600.0  # force stale timestamp even while leased
            async with m_locked._op_lock:
                m_locked.last_active_at = now - 3600.0
                reaped = await pool.reap_idle_sessions(idle_ttl_sec=60.0)

        # ONLY truly_idle is reaped; all three busy sessions survive with refreshed last_active_at!
        assert reaped == ["truly_idle::default"]
        assert "busy_leased::default" in pool.sessions
        assert "busy_locked::default" in pool.sessions
        assert "busy_inflight::default" in pool.sessions
        assert m_leased.last_active_at > now - 30.0
        assert m_locked.last_active_at > now - 30.0
        assert m_inflight.last_active_at > now - 30.0

        # Clean up for max-session eviction test
        in_flight.clear()
        await pool.close_all()

        # Max-session eviction test (max_sessions=2): oldest is BUSY, newer is IDLE -> MUST evict newer idle!
        pool.max_sessions = 2
        m_old_busy = _add_stale_mgr("old_busy::default", 500.0)
        _add_stale_mgr("new_idle::default", 10.0)

        async with pool.acquire_session("old_busy::default", create=False):
            m_old_busy.last_active_at = now - 500.0  # still oldest
            m_third = await pool.get_or_create("third::default")
            assert m_third is not None
            assert "old_busy::default" in pool.sessions
            assert "new_idle::default" not in pool.sessions
            assert "third::default" in pool.sessions

            # Now BOTH remaining sessions (old_busy and third) are busy -> creating 4th MUST raise, NOT evict!
            async with pool.acquire_session("third::default", create=False):
                with pytest.raises(RuntimeError, match="上限"):
                    await pool.get_or_create("fourth::default")
                assert "old_busy::default" in pool.sessions
                assert "third::default" in pool.sessions

        await pool.close_all()

    async def _run() -> None:
        await _exercise_pool(camoucat_driver.CamoucatSessionPool(max_sessions=6), is_browser_pool=False)
        await _exercise_pool(chrome_driver.BrowserSessionPool(max_sessions=6), is_browser_pool=True)

    asyncio.run(_run())

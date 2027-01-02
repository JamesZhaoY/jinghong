"""Tests for Cron expression parser, atomic Cron scheduler claiming,
SourceBatchCoordinator concurrency/mailbox-pool/cancel/retry/CSV export,
and FastAPI source_jobs router.
"""

from __future__ import annotations

import asyncio
import csv
import io
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from host.cron_expr import (
    describe_cron,
    next_cron_timestamp,
    preview_cron_runs,
    validate_cron_expression,
)
from host.mail_site_usage import SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PREFER_ID
from host.routes.source_jobs import build_source_jobs_router
from host.source_batch_jobs import (
    SourceBatchCoordinator,
    claim_due_cron_sources,
    ensure_source_batch_schema,
    update_source_cron,
)
from host.state_db import HostStateStore


# ---------------------------------------------------------------------------
# 1. Cron Expression Parser & Calculator
# ---------------------------------------------------------------------------


def test_cron_presets_and_validation() -> None:
    assert validate_cron_expression("@hourly") == "0 * * * *"
    assert validate_cron_expression("@daily") == "0 0 * * *"
    assert validate_cron_expression("@weekly") == "0 0 * * 0"
    assert validate_cron_expression("@monthly") == "0 0 1 * *"
    assert validate_cron_expression("@every_15m") == "*/15 * * * *"
    assert validate_cron_expression("@every_30m") == "*/30 * * * *"
    assert validate_cron_expression("  5   8   *   *   1-5 ") == "5 8 * * 1-5"

    assert "15" in describe_cron("@every_15m")
    assert "08:00" in describe_cron("0 8 * * *")
    assert "Monday" in describe_cron("0 9 * * 1")
    assert "day 1" in describe_cron("@monthly").lower()


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "   ",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 0 *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "10-5 * * * *",
        "1,,2 * * * *",
        "1-2-3 * * * *",
        "@not_a_preset",
        "abc * * * *",
    ],
)
def test_cron_invalid_expressions_raise(bad_expr: str) -> None:
    with pytest.raises(ValueError):
        validate_cron_expression(bad_expr)


def test_cron_ranges_steps_lists_and_sunday_alias() -> None:
    # Base: 2026-01-01 00:00:00 UTC (Thursday, cron dow=4)
    base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()

    # Step & range: minutes 10, 20, 30, 40, 50
    runs = preview_cron_runs("10-50/10 * * * *", count=5, after=base, tz_name="UTC")
    assert len(runs) == 5
    mins = [datetime.fromtimestamp(ts, tz=timezone.utc).minute for ts in runs]
    assert mins == [10, 20, 30, 40, 50]

    # Explicit list
    runs_list = preview_cron_runs("5,25,45 * * * *", count=3, after=base, tz_name="UTC")
    assert [datetime.fromtimestamp(ts, tz=timezone.utc).minute for ts in runs_list] == [5, 25, 45]

    # Sunday as both 0 and 7 -> 2026-01-04 is Sunday
    t_sun0 = next_cron_timestamp("0 9 * * 0", after=base, tz_name="UTC")
    t_sun7 = next_cron_timestamp("0 9 * * 7", after=base, tz_name="UTC")
    assert t_sun0 == t_sun7
    dt_sun = datetime.fromtimestamp(t_sun0, tz=timezone.utc)
    assert (dt_sun.year, dt_sun.month, dt_sun.day, dt_sun.hour, dt_sun.minute) == (2026, 1, 4, 9, 0)

    # Range 5-7 includes Friday(5), Saturday(6), Sunday(0)
    runs_wknd = preview_cron_runs("0 12 * * 5-7", count=3, after=base, tz_name="UTC")
    days_wknd = [datetime.fromtimestamp(ts, tz=timezone.utc).day for ts in runs_wknd]
    assert days_wknd == [2, 3, 4]


def test_cron_dom_and_dow_semantics() -> None:
    # 2026-01-01 is Thursday.
    # Monday Jan 5 (dow=1), 15th Jan 15 (dom=15), Monday Jan 12 (dow=1), Monday Jan 19 (dow=1).
    base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()

    # Both DOM (15) and DOW (1 = Monday) restricted -> OR semantics!
    runs_or = preview_cron_runs("0 0 15 * 1", count=4, after=base, tz_name="UTC")
    dates_or = [(datetime.fromtimestamp(ts, tz=timezone.utc).month, datetime.fromtimestamp(ts, tz=timezone.utc).day) for ts in runs_or]
    assert dates_or == [(1, 5), (1, 12), (1, 15), (1, 19)]

    # Only DOM restricted -> 15th of Jan, Feb, Mar
    runs_dom = preview_cron_runs("0 0 15 * *", count=3, after=base, tz_name="UTC")
    dates_dom = [(datetime.fromtimestamp(ts, tz=timezone.utc).month, datetime.fromtimestamp(ts, tz=timezone.utc).day) for ts in runs_dom]
    assert dates_dom == [(1, 15), (2, 15), (3, 15)]

    # Only DOW restricted -> Mondays Jan 5, 12, 19
    runs_dow = preview_cron_runs("0 0 * * 1", count=3, after=base, tz_name="UTC")
    dates_dow = [(datetime.fromtimestamp(ts, tz=timezone.utc).month, datetime.fromtimestamp(ts, tz=timezone.utc).day) for ts in runs_dow]
    assert dates_dow == [(1, 5), (1, 12), (1, 19)]


def test_cron_timezone_and_bounded_search() -> None:
    # 2026-01-01 00:00 UTC is 2026-01-01 08:00 Asia/Shanghai.
    base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()

    # 08:30 Asia/Shanghai == 00:30 UTC
    ts_sh = next_cron_timestamp("30 8 * * *", after=base, tz_name="Asia/Shanghai")
    dt_sh = datetime.fromtimestamp(ts_sh, tz=ZoneInfo("Asia/Shanghai"))
    dt_utc = datetime.fromtimestamp(ts_sh, tz=timezone.utc)
    assert (dt_sh.hour, dt_sh.minute) == (8, 30)
    assert (dt_utc.hour, dt_utc.minute) == (0, 30)

    # Invalid timezone falls back safely to UTC
    ts_fallback = next_cron_timestamp("30 8 * * *", after=base, tz_name="Mars/Olympus_Mons")
    dt_fb = datetime.fromtimestamp(ts_fallback, tz=timezone.utc)
    assert (dt_fb.hour, dt_fb.minute) == (8, 30)

    # Leap day (Feb 29, 2028) is within 4 years of 2026-01-01
    ts_leap = next_cron_timestamp("0 0 29 2 *", after=base, tz_name="UTC")
    dt_leap = datetime.fromtimestamp(ts_leap, tz=timezone.utc)
    assert (dt_leap.year, dt_leap.month, dt_leap.day) == (2028, 2, 29)

    # Impossible calendar date (Feb 31) terminates quickly via 4-year bound
    with pytest.raises(ValueError, match="4"):
        next_cron_timestamp("0 0 31 2 *", after=base, tz_name="UTC")


# ---------------------------------------------------------------------------
# 2. Cron Persistence & Atomic Claiming
# ---------------------------------------------------------------------------


def _make_store(tmp_path: Path) -> HostStateStore:
    store = HostStateStore(data_dir=tmp_path / "data")
    with store._lock, store._connect() as conn:
        ensure_source_batch_schema(conn)
        # Idempotency check
        ensure_source_batch_schema(conn)
    return store


def _create_sample_script(store: HostStateStore, *, site: str = "example.com") -> dict[str, Any]:
    return store.create_source_script(
        site=site,
        title="Batch Reg Script",
        filename="reg.py",
        language="python",
        code='import argparse\np = argparse.ArgumentParser()\np.add_argument("--email")\nprint("ok")\n',
    )


def test_update_source_cron_and_atomic_claim(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store)

    updated = update_source_cron(
        store,
        src["id"],
        enabled=True,
        cron_expr="@every_15m",
        tz_name="Asia/Shanghai",
        params={"mode": "fast"},
    )
    assert updated["schedule_enabled"] is True
    assert updated["schedule_cron"] == "*/15 * * * *"
    assert updated["schedule_tz"] == "Asia/Shanghai"
    assert updated["schedule_interval_min"] == 0
    assert updated["next_run_at"] > time.time()

    # Audit log recorded
    with store._lock, store._connect() as conn:
        audit_row = conn.execute(
            "SELECT category, action FROM audit_logs WHERE category = 'source_schedule' AND action = 'update'"
        ).fetchone()
        assert audit_row is not None

        # Force next_run_at into the past to test atomic claim
        due_ts = time.time() - 10.0
        conn.execute("UPDATE source_scripts SET next_run_at = ? WHERE id = ?", (due_ts, src["id"]))

    now_ts = time.time()

    # Concurrent threads attempting to claim at the exact same timestamp: only ONE succeeds!
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _i: claim_due_cron_sources(store, now=now_ts), range(4)))

    claimed_flat = [item for batch in results for item in batch]
    assert len(claimed_flat) == 1
    assert claimed_flat[0]["id"] == src["id"]
    assert claimed_flat[0]["schedule_cron"] == "*/15 * * * *"
    assert claimed_flat[0]["schedule_tz"] == "Asia/Shanghai"
    assert claimed_flat[0]["next_run_at"] > now_ts

    # Immediate re-claim at same timestamp returns empty
    assert claim_due_cron_sources(store, now=now_ts) == []


# ---------------------------------------------------------------------------
# 3. SourceBatchCoordinator Unit Tests
# ---------------------------------------------------------------------------


class FakeSourceRunner:
    """Async mock of SourceExecutionRunner recording concurrency, params, and cancellations."""

    def __init__(
        self,
        store: HostStateStore,
        *,
        delay: float = 0.04,
        fail_emails: set[str] | None = None,
        secret_in_output: str = "",
        formula_in_error: str = "",
    ) -> None:
        self.store = store
        self.delay = delay
        self.fail_emails = set(fail_emails or set())
        self.secret_in_output = secret_in_output
        self.formula_in_error = formula_in_error
        self.current_running = 0
        self.peak_running = 0
        self.started_calls: list[dict[str, Any]] = []
        self.stopped_exec_ids: list[str] = []
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._stopped: set[str] = set()

    async def start_execution(
        self,
        source_id: str,
        *,
        params: dict[str, Any] | None = None,
        use_proxy: bool | None = None,
        proxy_region: str | None = None,
        use_mail: bool | None = None,
        mail_provider: str | None = None,
        mail_domain: str | None = None,
        timeout_sec: float = 300.0,
        vault_ids: list[str] | None = None,
        auto_save_vault: bool = False,
        trigger_kind: str = "manual",
    ) -> dict[str, Any]:
        exec_id = f"exec_{uuid.uuid4().hex[:10]}"
        p = dict(params or {})
        self.started_calls.append(
            {
                "exec_id": exec_id,
                "source_id": source_id,
                "params": p,
                "trigger_kind": trigger_kind,
                "use_proxy": use_proxy,
                "proxy_region": proxy_region,
                "auto_save_vault": auto_save_vault,
            }
        )
        rec = self.store.create_source_execution(
            exec_id=exec_id,
            source_id=source_id,
            source_title="Batch Reg Script",
            filename="reg.py",
            params=p,
            extra_args=[],
            use_proxy=bool(use_proxy),
            proxy_region=str(proxy_region or "any"),
            use_mail=bool(use_mail),
            mail_provider=str(mail_provider or "any"),
            mail_domain=str(mail_domain or ""),
            trigger_kind=trigger_kind,
        )

        async def _finish() -> None:
            self.current_running += 1
            self.peak_running = max(self.peak_running, self.current_running)
            try:
                await asyncio.sleep(self.delay)
                if exec_id in self._stopped:
                    self.store.finish_source_execution(
                        exec_id,
                        status="stopped",
                        exit_code=-1,
                        log_text="stopped",
                        duration_ms=self.delay * 1000,
                        error_message="cancelled",
                    )
                    return
                email = str(p.get("email") or "")
                should_fail = email in self.fail_emails or bool(p.get("force_fail"))
                if should_fail:
                    err = self.formula_in_error or f"failed for {email or 'item'}"
                    if self.secret_in_output:
                        err = f"{err} token={self.secret_in_output}"
                    self.store.finish_source_execution(
                        exec_id,
                        status="failed",
                        exit_code=1,
                        log_text="error",
                        duration_ms=self.delay * 1000,
                        error_message=err,
                        outputs=[],
                    )
                else:
                    outputs = [{"email": email, "ok": True}]
                    if self.secret_in_output:
                        outputs.append({"leaked": self.secret_in_output})
                    self.store.finish_source_execution(
                        exec_id,
                        status="succeeded",
                        exit_code=0,
                        log_text="done",
                        duration_ms=self.delay * 1000,
                        outputs=outputs,
                    )
            finally:
                self.current_running -= 1

        self._tasks[exec_id] = asyncio.create_task(_finish())
        return rec

    async def stop_execution(self, exec_id: str) -> dict[str, Any]:
        self._stopped.add(exec_id)
        self.stopped_exec_ids.append(exec_id)
        task = self._tasks.get(exec_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        self.store.finish_source_execution(
            exec_id,
            status="stopped",
            exit_code=-1,
            log_text="stopped",
            duration_ms=10.0,
            error_message="stopped by cancel",
        )
        return self.store.get_source_execution(exec_id) or {"id": exec_id, "status": "stopped"}


async def _wait_job_done(coord: SourceBatchCoordinator, job_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = coord.get_job(job_id)
        if job and job["status"] not in ("queued", "running"):
            return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def _seed_mailboxes(store: HostStateStore) -> dict[str, str]:
    now = time.time()
    store._ensure_system_mail_tags_seeded()
    vip_tag = store.create_mail_tag("VIP", color="blue")
    with store._lock, store._connect() as conn:
        accounts = [
            ("free1@outlook.com", "hotmail", "microsoft", "ready"),
            ("free2@outlook.com", "hotmail", "microsoft", "ready"),
            ("prefer@outlook.com", "hotmail", "microsoft", "ready"),
            ("paused@outlook.com", "hotmail", "microsoft", "ready"),
            ("occupied@outlook.com", "hotmail", "microsoft", "ready"),
            ("failed_usage@outlook.com", "hotmail", "microsoft", "ready"),
            ("other_provider@icloud.com", "icloud", "icloud_imap", "ready"),
        ]
        for email, source, kind, status in accounts:
            conn.execute(
                """
                INSERT INTO mail_accounts (email, source, kind, status, has_token, synced_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (email, source, kind, status, now),
            )
        # Tag VIP on all outlook ones except free2
        for em in ("free1@outlook.com", "prefer@outlook.com", "paused@outlook.com", "occupied@outlook.com", "failed_usage@outlook.com"):
            conn.execute(
                "INSERT INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                (em, vip_tag["id"], now),
            )
        # Mark prefer & paused system tags
        conn.execute(
            "INSERT INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
            ("prefer@outlook.com", SYSTEM_TAG_PREFER_ID, now),
        )
        conn.execute(
            "INSERT INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
            ("paused@outlook.com", SYSTEM_TAG_PAUSE_ID, now),
        )
        # Mark occupied@outlook.com as actively registered on example.com
        conn.execute(
            """
            INSERT INTO mail_site_usages (id, email, site_key, purpose, status, created_at, updated_at)
            VALUES ('musg_1', 'occupied@outlook.com', 'example.com', 'register', 'registered', ?, ?)
            """,
            (now, now),
        )
        # Mark failed_usage@outlook.com as failed on example.com (should still be eligible!)
        conn.execute(
            """
            INSERT INTO mail_site_usages (id, email, site_key, purpose, status, created_at, updated_at)
            VALUES ('musg_2', 'failed_usage@outlook.com', 'example.com', 'register', 'failed', ?, ?)
            """,
            (now, now),
        )
    return {"vip_tag_id": vip_tag["id"]}


@pytest.mark.asyncio
async def test_batch_concurrency_cap_and_mixed_results_and_retry_failed(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store)
    runner = FakeSourceRunner(
        store,
        delay=0.05,
        fail_emails={"b2@test.com", "b5@test.com"},
    )
    coord = SourceBatchCoordinator(store, runner)

    items = [{"label": f"user-{i}", "mail_email": f"b{i}@test.com", "params": {"idx": i}} for i in range(6)]
    job = await coord.create_and_start_job(
        src["id"],
        concurrency=2,
        items=items,
        base_params={"env": "staging"},
        use_proxy=False,
    )
    final_job = await _wait_job_done(coord, job["id"])

    assert runner.peak_running <= 2
    assert runner.peak_running == 2
    assert final_job["status"] == "partial"
    assert final_job["total_items"] == 6
    assert final_job["completed_items"] == 6
    assert final_job["succeeded_items"] == 4
    assert final_job["failed_items"] == 2
    assert final_job["cancelled_items"] == 0

    # Verify base_params + mail_email injected into every call
    assert all(call["params"]["env"] == "staging" for call in runner.started_calls)
    assert all(call["trigger_kind"] == "batch" for call in runner.started_calls)

    # Retry ONLY failed items (should succeed now once fail_emails cleared)
    runner.fail_emails.clear()
    retry_job = await coord.retry_failed_items(job["id"])
    assert retry_job["id"] != job["id"]
    assert retry_job["total_items"] == 2

    retry_done = await _wait_job_done(coord, retry_job["id"])
    assert retry_done["status"] == "completed"
    assert retry_done["succeeded_items"] == 2
    assert retry_done["failed_items"] == 0

    detail = coord.get_job_detail(retry_job["id"])
    assert detail is not None
    _, retry_items = detail
    assert [it["mail_email"] for it in retry_items] == ["b2@test.com", "b5@test.com"]
    assert [it["params"]["idx"] for it in retry_items] == [2, 5]

    await coord.shutdown()


@pytest.mark.asyncio
async def test_batch_mailbox_auto_select_excludes_occupied_and_paused(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store, site="example.com")
    _seed_mailboxes(store)

    runner = FakeSourceRunner(store, delay=0.01)
    coord = SourceBatchCoordinator(store, runner)

    job = await coord.create_and_start_job(
        src["id"],
        concurrency=3,
        mail_auto_select={
            "count": 10,
            "tag": "VIP",
            "provider": "microsoft",
            "exclude_site": "example.com",
        },
        use_proxy=False,
    )
    final_job = await _wait_job_done(coord, job["id"])
    assert final_job["status"] == "completed"

    detail = coord.get_job_detail(job["id"])
    assert detail is not None
    _, items = detail
    picked = [it["mail_email"] for it in items]

    # Must include prefer@ (first!), failed_usage@, free1@
    # Must EXCLUDE occupied@ (registered), paused@ (pause tag), free2@ (no VIP tag), other_provider@ (icloud)
    assert picked[0] == "prefer@outlook.com"
    assert set(picked) == {"prefer@outlook.com", "free1@outlook.com", "failed_usage@outlook.com"}
    assert all(it["params"]["email"] == it["mail_email"] for it in items)

    await coord.shutdown()


@pytest.mark.asyncio
async def test_batch_cancel_job_stops_running_and_cancels_pending(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store)
    runner = FakeSourceRunner(store, delay=2.0)
    coord = SourceBatchCoordinator(store, runner)

    items = [{"label": f"slow-{i}", "mail_email": f"slow{i}@test.com"} for i in range(5)]
    job = await coord.create_and_start_job(src["id"], concurrency=2, items=items, use_proxy=False)

    # Wait briefly until 2 workers have started
    for _ in range(50):
        if len(runner.started_calls) >= 2:
            break
        await asyncio.sleep(0.02)

    cancelled = await coord.cancel_job(job["id"])
    assert cancelled["status"] == "cancelled"
    assert len(runner.stopped_exec_ids) >= 1

    detail = coord.get_job_detail(job["id"])
    assert detail is not None
    _, detail_items = detail
    assert all(it["status"] == "cancelled" for it in detail_items)
    assert cancelled["cancelled_items"] == 5

    await coord.shutdown()


@pytest.mark.asyncio
async def test_batch_csv_export_formula_defense_and_secret_redaction(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store)
    secret_val = "JinghongTopSecret_987654321"
    vault_entry = store.create_vault_entry(
        site="example.com",
        kind="api_key",
        label="Test Key",
        account="svc",
        secret=secret_val,
    )

    runner = FakeSourceRunner(
        store,
        delay=0.01,
        fail_emails={"evil@test.com"},
        secret_in_output=secret_val,
        formula_in_error="=CMD|' /C calc'!A0",
    )
    coord = SourceBatchCoordinator(store, runner)

    items = [
        {"label": "+SUM(A1:A5)", "mail_email": "ok@test.com"},
        {"label": "@HYPERLINK(1)", "mail_email": "evil@test.com"},
        {"label": "-2+3", "mail_email": "neg@test.com"},
    ]
    job = await coord.create_and_start_job(src["id"], concurrency=2, items=items, use_proxy=False)
    await _wait_job_done(coord, job["id"])

    filename, csv_text = coord.export_job_csv(job["id"])
    assert filename.startswith("batch_") and filename.endswith(".csv")
    # Secret must NEVER appear in exported CSV
    assert secret_val not in csv_text
    assert f"{{{{vault:{vault_entry['id']}}}}}" in csv_text

    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 3
    assert rows[0]["label"] == "'+SUM(A1:A5)"
    assert rows[1]["label"] == "'@HYPERLINK(1)"
    assert rows[2]["label"] == "'-2+3"
    assert rows[1]["error_message"].startswith("'=CMD|")

    # Verify audit entries for create & export
    with store._lock, store._connect() as conn:
        actions = {
            str(r["action"])
            for r in conn.execute("SELECT action FROM audit_logs WHERE category = 'source_batch'").fetchall()
        }
    assert {"create", "export"}.issubset(actions)

    await coord.shutdown()


# ---------------------------------------------------------------------------
# 4. FastAPI Router End-to-End Tests
# ---------------------------------------------------------------------------


def test_source_jobs_router_endpoints(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = _create_sample_script(store, site="example.com")
    runner = FakeSourceRunner(store, delay=0.01, fail_emails={"fail@test.com"})
    ctx = SimpleNamespace(store=store, source_runner=runner)

    app = FastAPI()
    app.include_router(build_source_jobs_router(ctx))  # type: ignore[arg-type]

    with TestClient(app) as client:
        # 1. Cron preview (valid)
        r = client.post(
            "/api/sources/cron/preview",
            json={"cron_expr": "0 8 * * 1-5", "tz_name": "Asia/Shanghai", "count": 5},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is True
        assert body["normalized"] == "0 8 * * 1-5"
        assert len(body["next_runs"]) == 5
        assert body["next_runs"] == sorted(body["next_runs"])

        # 2. Cron preview (invalid)
        r_bad = client.post("/api/sources/cron/preview", json={"cron_expr": "99 * * * *"})
        assert r_bad.status_code == 200
        assert r_bad.json()["valid"] is False

        # 3. PUT & GET source cron
        r_put = client.put(
            f"/api/sources/{src['id']}/cron",
            json={"enabled": True, "cron_expr": "@hourly", "tz_name": "UTC"},
        )
        assert r_put.status_code == 200
        assert r_put.json()["source"]["schedule_cron"] == "0 * * * *"
        assert r_put.json()["source"]["schedule_enabled"] is True

        r_get = client.get(f"/api/sources/{src['id']}/cron")
        assert r_get.status_code == 200
        assert r_get.json()["cron"]["cron_expr"] == "0 * * * *"

        # 404 on unknown source
        assert client.put("/api/sources/missing/cron", json={"enabled": True, "cron_expr": "@hourly"}).status_code == 404
        # 400 on invalid cron
        assert client.put(f"/api/sources/{src['id']}/cron", json={"enabled": True, "cron_expr": "bad"}).status_code == 400

        # 4. Create batch job
        r_create = client.post(
            f"/api/sources/{src['id']}/batch-jobs",
            json={
                "concurrency": 2,
                "use_proxy": False,
                "items": [
                    {"label": "ok-row", "mail_email": "ok@test.com"},
                    {"label": "fail-row", "mail_email": "fail@test.com"},
                ],
            },
        )
        assert r_create.status_code == 200
        job_id = r_create.json()["job"]["id"]

        # Poll via GET detail until finished
        detail_body: dict[str, Any] = {}
        for _ in range(100):
            r_det = client.get(f"/api/sources/batch-jobs/{job_id}")
            assert r_det.status_code == 200
            detail_body = r_det.json()
            if detail_body["job"]["status"] not in ("queued", "running"):
                break
            time.sleep(0.02)

        assert detail_body["job"]["status"] == "partial"
        assert len(detail_body["items"]) == 2

        # 5. List jobs
        r_list = client.get(f"/api/sources/batch-jobs?source_id={src['id']}")
        assert r_list.status_code == 200
        assert any(j["id"] == job_id for j in r_list.json()["jobs"])

        # 6. Retry failed
        runner.fail_emails.clear()
        r_retry = client.post(f"/api/sources/batch-jobs/{job_id}/retry-failed")
        assert r_retry.status_code == 200
        retry_id = r_retry.json()["job"]["id"]
        assert retry_id != job_id
        assert r_retry.json()["job"]["total_items"] == 1

        # 7. Export CSV
        r_exp = client.get(f"/api/sources/batch-jobs/{job_id}/export")
        assert r_exp.status_code == 200
        assert "text/csv" in r_exp.headers["content-type"]
        assert "attachment;" in r_exp.headers["content-disposition"]
        assert r_exp.headers["cache-control"] == "no-store"
        assert "ok-row" in r_exp.text
        assert "fail-row" in r_exp.text

        # 8. Cancel endpoint on nonexistent job returns 404
        assert client.post("/api/sources/batch-jobs/bjob_missing/cancel").status_code == 404


def test_workbench_app_source_batch_route_not_shadowed_by_source_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: in full create_workbench_app(), GET /api/sources/batch-jobs must NOT be
    shadowed by GET /api/sources/{source_id} from build_assets_router."""
    monkeypatch.setenv("WORKBENCH_ENV", "test")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SANDBOX_ROOT", str(tmp_path / "sandbox"))
    from host.app import create_workbench_app

    app = create_workbench_app()
    client = TestClient(app)
    resp = client.get("/api/sources/batch-jobs?limit=10")
    assert resp.status_code == 200
    assert resp.json() == {"jobs": []}

    resp_prof = client.get("/api/browser-profiles/enriched")
    assert resp_prof.status_code == 200
    assert "profiles" in resp_prof.json()

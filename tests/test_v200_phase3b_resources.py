"""Phase 3B (B2) tests for Resource Monitor server_now preview & allowlisted reclaim history."""

from __future__ import annotations

import secrets
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from host.app import create_workbench_app
from host.resource_monitor import summarize_reclaim_audit_entry


@pytest.fixture
def resource_workbench(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_ENV", "development")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    monitor = app.state.resource_monitor
    monkeypatch.setattr(
        monitor.docker_mgr,
        "sandbox_rpc",
        AsyncMock(return_value={"ok": True, "subprocesses": {}, "browser_sessions": {}, "http_pool": {}}),
    )
    monkeypatch.setattr(
        monitor.docker_mgr,
        "gateway_request",
        AsyncMock(return_value={"ok": True, "slots": []}),
    )
    yield app, store, monitor
    store.reset_connections()


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/",
        headers={"X-Requested-With": "jinghong"},
    )


@pytest.mark.asyncio
async def test_reclaim_preview_includes_server_now_and_configurable_ttl(resource_workbench):
    app, _, monitor = resource_workbench
    monitor.preview_ttl_sec = 45.0
    async with _client(app) as client:
        before = time.time()
        resp = await client.post(
            "system/resources/reclaim",
            json={"targets": ["all"], "dry_run": True},
        )
        after = time.time()
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["dry_run"] is True
        assert data["preview_id"]
        assert before - 1 <= data["server_now"] <= after + 1
        assert abs((data["expires_at"] - data["server_now"]) - 45.0) < 1.0


@pytest.mark.asyncio
async def test_reclaim_history_reads_audit_logs_with_allowlist_and_redaction(resource_workbench):
    app, store, _ = resource_workbench
    secret_val = "sk-live-" + secrets.token_hex(12)
    store.create_vault_entry(
        site="secret.example.com",
        kind="api_key",
        label="test",
        account="ops",
        secret=secret_val,
    )
    # Write a reclaim audit entry containing both valid summary fields and an unexpected secret field.
    store.log_audit(
        "resource_monitor",
        "reclaim",
        {
            "targets": ["browser_sessions", "proxy_slots", "invalid_cat"],
            "preview_id": "prev_abc123",
            "reclaimed": {
                "browser_sessions": {"closed_count": 2, "closed": ["r1::default", "r2::default"]},
                "proxy_slots": {"released_count": 1, "released": [4]},
            },
            "skipped_state_changed": {"proxy_slots": [5]},
            "errors": [f"gateway timeout with {secret_val}"],
            "remaining_leaks": 1,
            "unexpected_raw_blob": f"SHOULD_NOT_LEAK {secret_val}",
        },
    )
    # Unrelated audit category must not appear in resource history.
    store.log_audit("auth", "login", {"user": "admin"})

    async with _client(app) as client:
        resp = await client.get("system/resources/history?limit=10")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["total"] == 1
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["targets"] == ["browser_sessions", "proxy_slots"]
        assert item["preview_id"] == "prev_abc123"
        assert item["reclaimed_counts"] == {"browser_sessions": 2, "proxy_slots": 1}
        assert item["reclaimed_total"] == 3
        assert item["skipped_counts"] == {"proxy_slots": 1}
        assert item["skipped_total"] == 1
        assert item["remaining_leaks"] == 1
        assert item["error_count"] == 1
        assert item["ok"] is False
        # Allowlist guarantees arbitrary fields are dropped and secrets are redacted
        assert "unexpected_raw_blob" not in item
        assert secret_val not in str(item)


def test_summarize_reclaim_audit_entry_handles_real_runtime_contracts():
    """Verify P2-01 alignment with real sandbox/server.py, code_runner.py, and remote_approval.py payloads."""
    summary = summarize_reclaim_audit_entry(
        {
            "id": 9,
            "ts": 1700000000.0,
            "detail": {
                "targets": ["all"],
                "preview_id": "p1",
                "reclaimed": {
                    "subprocesses": {
                        "python": {"killed": 2, "pruned": 0, "pids": [101, 102], "skipped_state_changed": []},
                        "source_exec": {"stopped": 1, "exec_ids": ["ex_1"], "skipped_state_changed": []},
                        "rea": {
                            "killed_env_procs": 0,
                            "pruned_env_procs": 0,
                            "reset_mcp": True,
                            "mcp_reason": "idle",
                            "skipped_state_changed": [],
                        },
                    },
                    "http_pools": {
                        "llm_gateway": {"closed": 2, "pruned": 1, "skipped_state_changed": []},
                        "yescaptcha": {"closed": 1, "pruned": 0, "skipped_state_changed": []},
                        "sandbox_protocol_pool": {"closed": 1, "pruned": 1, "closed_clients": 1, "pruned_closed_entries": 1},
                    },
                    "remote_approvals": {
                        "pruned_records": 4,
                        "pruned_consumed": 2,
                        "pruned_expired": 2,
                        "pruned_rate_limit_keys": 3,
                        "remaining_active": 1,
                    },
                    "stalled_runs": {"stopped_count": 1, "stopped": ["run_stuck"]},
                },
                "skipped_state_changed": {},
                "errors": [],
                "remaining_leaks": 0,
            },
        }
    )
    assert summary["reclaimed_counts"] == {
        "subprocesses": 4,
        "http_pools": 6,
        "remote_approvals": 7,
        "stalled_runs": 1,
    }
    assert summary["reclaimed_total"] == 18
    assert summary["ok"] is True

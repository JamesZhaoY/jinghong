"""Regression tests for runtime defaults and lightweight database metrics."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import host.agent_orchestrator as agent_orchestrator_mod
import host.llm_gateway as llm_gateway_mod
import host.state_db as state_db_mod
from host.state_db import HostStateStore
from host.watchdog.service import SystemWatchdog


def test_watchdog_action_gate_is_opt_in_and_explicit_choice_persists(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    settings = store.get_settings()
    assert settings["watchdog_mode"] == "protect"
    assert settings["watchdog_redact_pii"] is True
    assert settings["watchdog_inbound_isolation"] is True
    assert settings["watchdog_action_gate"] is False
    assert SystemWatchdog(store=store).get_config().action_gate is False

    updated = store.update_settings({"watchdog_action_gate": True})
    assert updated["watchdog_action_gate"] is True
    assert store.get_settings()["watchdog_action_gate"] is True
    assert SystemWatchdog(store=store).get_config().action_gate is True


def test_pre_v2_watchdog_unrelated_update_does_not_silently_reenable_action_gate(tmp_path: Path) -> None:
    """Upgraded users whose secrets.json predates v2 must not see action_gate flip True on unrelated edits."""
    store = HostStateStore(data_dir=tmp_path)
    wd = SystemWatchdog(store=store)

    # Simulate legacy secrets.json from before watchdog_gate_default_v2.
    sec = store._read_secrets()
    sec["settings"]["watchdog_mode"] = "protect"
    sec["settings"]["watchdog_action_gate"] = True
    sec["settings"].pop("watchdog_gate_default_v2", None)
    store._write_secrets(sec)

    assert wd.get_config().action_gate is False

    # Changing an unrelated watchdog option must keep action_gate False (what the user saw).
    status_after = wd.update_config({"watchdog_log_allowed": True}, actor="host_api")
    assert status_after["config"]["watchdog_log_allowed"] is True
    assert status_after["config"]["watchdog_action_gate"] is False
    assert wd.get_config().action_gate is False
    assert store.get_settings()["watchdog_action_gate"] is False

    # Explicit opt-in still works and persists.
    status_enabled = wd.update_config({"watchdog_action_gate": True}, actor="host_api")
    assert status_enabled["config"]["watchdog_action_gate"] is True
    assert wd.get_config().action_gate is True


def test_db_metrics_report_connection_cost_and_connect_busy_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HostStateStore(data_dir=tmp_path)
    before = store.get_db_metrics()
    assert before["connections"] > 0
    assert isinstance(store.list_mail_tags(), list)
    after = store.get_db_metrics()
    assert after["connections"] > before["connections"]
    assert after["avg_ms"] >= 0
    assert after["max_ms"] >= 0
    assert after["busy_errors"] == 0

    def _raise_locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(state_db_mod.sqlite3, "connect", _raise_locked)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        with store._connect():
            pass
    after_locked = store.get_db_metrics()
    assert after_locked["busy_errors"] == 1
    assert after_locked["connections"] == after["connections"] + 1


def test_refactored_facade_modules_export_primary_symbols_in_dunder_all() -> None:
    for mod, required in (
        (state_db_mod, ("HostStateStore", "redact_secret_values", "parse_api_keys")),
        (agent_orchestrator_mod, ("AgentOrchestrator", "ActiveRunState", "SYSTEM_PROMPT")),
        (llm_gateway_mod, ("UnifiedLLMGateway", "LLMHTTPError", "NormalizedLLMResponse")),
    ):
        exported = set(getattr(mod, "__all__", ()))
        for name in required:
            assert name in exported, f"{mod.__name__}.__all__ missing {name}"
            assert hasattr(mod, name), f"{mod.__name__} missing attribute {name}"
        for name in exported:
            assert hasattr(mod, name), f"{mod.__name__}.__all__ lists nonexistent {name}"

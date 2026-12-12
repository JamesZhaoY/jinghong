"""P0 acceptance persistence and interrupted-run recovery tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from host.agent_orchestrator import AgentOrchestrator, _patch_unanswered_tool_calls
from host.state_db import HostStateStore


def test_checkpoint_persists_independently_of_bounded_event_history(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path)
    checkpoint = {"label": "verified", "next_action": "inspect current page"}
    store.save_agent_run(
        "run_checkpoint",
        title="checkpoint",
        provider_id="p1",
        status="running",
        messages=[],
        events=[{"kind": f"event_{index}"} for index in range(350)],
        checkpoint=checkpoint,
    )

    saved = store.get_agent_run("run_checkpoint")
    assert saved is not None
    assert len(saved["events"]) == 300
    assert saved["checkpoint"] == checkpoint

    store.save_agent_run(
        "run_checkpoint",
        title="checkpoint",
        provider_id="p1",
        status="stopped",
        messages=[],
        events=[],
    )
    assert store.get_agent_run("run_checkpoint")["checkpoint"] == checkpoint


def test_patch_unanswered_tool_calls_preserves_completed_calls() -> None:
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "done", "name": "browser_snapshot"},
                {"id": "uncertain", "name": "protocol_http_request"},
            ],
        },
        {"role": "tool", "tool_call_id": "done", "name": "browser_snapshot", "content": "{}"},
    ]
    patched = _patch_unanswered_tool_calls(messages, "restart")

    tool_results = {message.get("tool_call_id"): message for message in patched if message.get("role") == "tool"}
    assert set(tool_results) == {"done", "uncertain"}
    interrupted = tool_results["uncertain"]
    assert interrupted["tool_call_id"] == "uncertain"
    assert '"error_kind": "interrupted_unknown"' in interrupted["content"]


def test_recovery_scans_every_interrupted_run(tmp_path: Path) -> None:
    class Store:
        data_dir = tmp_path

        def __init__(self) -> None:
            self.saved: list[tuple[str, dict[str, Any]]] = []

        def list_interrupted_agent_runs(self) -> list[dict[str, str]]:
            return [{"id": f"run_{index:04d}", "status": "running"} for index in range(137)]

        def get_agent_run(self, run_id: str) -> dict[str, Any]:
            return {
                "id": run_id,
                "title": run_id,
                "provider_id": "p1",
                "messages": [{"role": "user", "content": "start"}],
                "events": [],
                "checkpoint": {"next_action": "reinspect"},
            }

        def save_agent_run(self, run_id: str, **kwargs: Any) -> None:
            self.saved.append((run_id, kwargs))

    store = Store()
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    orchestrator.store = store
    orchestrator.active_runs = {}

    assert orchestrator.recover_interrupted_runs() == 137
    assert len(store.saved) == 137
    recovered_messages = store.saved[-1][1]["messages"]
    assert recovered_messages[0]["role"] == "user"


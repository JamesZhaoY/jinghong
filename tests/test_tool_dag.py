"""Scheduler behavior: implicit edges, order preservation, failure and join semantics."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from host.tool_dag import (
    DependencyPolicy,
    NodeState,
    ToolDagScheduler,
    build_dag,
    preview_edges,
    resource_keys,
)


@dataclass
class FakeCall:
    id: str
    name: str
    arguments: dict[str, Any]


def test_browser_calls_on_same_instance_serialize() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_goto", {"url": "https://x", "browser_id": "b1"}),
            FakeCall("b", "browser_click", {"ref": "e3", "browser_id": "b1"}),
            FakeCall("c", "browser_snapshot", {"browser_id": "b2"}),
        ]
    )
    edges = {e["id"]: e["depends_on"] for e in preview_edges(nodes)}
    assert edges["a"] == []
    assert edges["b"] == ["a"]
    assert edges["c"] == []


def test_file_writes_to_same_path_serialize_but_distinct_paths_do_not() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "sandbox_fs", {"action": "write", "path": "out.txt"}),
            FakeCall("b", "sandbox_fs", {"action": "write", "path": "out.txt"}),
            FakeCall("c", "sandbox_fs", {"action": "write", "path": "other.txt"}),
        ]
    )
    edges = {e["id"]: e["depends_on"] for e in preview_edges(nodes)}
    assert edges["b"] == ["a"]
    assert edges["c"] == []


def test_explicit_dependency_wins_and_directives_are_stripped() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_snapshot", {"browser_id": "b1"}),
            FakeCall(
                "b",
                "browser_click",
                {"browser_id": "b9", "_depends_on": ["a"], "_join": "all_settled"},
            ),
        ]
    )
    node_b = nodes[1]
    assert node_b.depends_on == ["a"]
    assert node_b.policy is DependencyPolicy.ALL_SETTLED
    assert "_depends_on" not in node_b.arguments
    assert "_join" not in node_b.arguments


def test_explicit_dependency_keeps_inferred_resource_conflict() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_goto", {"browser_id": "b1"}),
            FakeCall("b", "browser_click", {"browser_id": "b1", "_depends_on": ["a"]}),
            FakeCall("c", "browser_snapshot", {"browser_id": "b1", "_depends_on": ["a"]}),
        ]
    )
    assert nodes[1].depends_on == ["a"]
    assert nodes[2].depends_on == ["a", "b"]


@pytest.mark.parametrize(
    "calls",
    [
        [FakeCall("a", "x", {"_depends_on": ["missing"]})],
        [FakeCall("a", "x", {"_depends_on": ["b"]}), FakeCall("b", "x", {"_depends_on": ["a"]})],
        [FakeCall("a", "x", {}), FakeCall("a", "y", {})],
    ],
)
def test_invalid_dependencies_are_rejected(calls) -> None:
    with pytest.raises(ValueError):
        build_dag(calls)


def test_proxy_and_browser_work_share_browser_resource() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "proxy_allocate_slot", {"browser_id": "b1"}),
            FakeCall("b", "browser_goto", {"browser_id": "b1"}),
        ]
    )
    assert nodes[1].depends_on == ["a"]


def test_checkpoint_and_validation_are_ordering_barriers() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_snapshot", {"browser_id": "b1"}),
            FakeCall("checkpoint", "task_checkpoint", {}),
            FakeCall("b", "browser_goto", {"browser_id": "b2"}),
            FakeCall("validate", "task_validate", {}),
            FakeCall("c", "sandbox_fs", {"path": "report.csv"}),
        ]
    )
    assert nodes[1].depends_on == ["a"]
    assert "checkpoint" in nodes[2].depends_on
    assert set(nodes[3].depends_on) >= {"a", "checkpoint", "b"}
    assert nodes[4].depends_on == ["validate"]


def test_resource_keys_cover_vision_mail_and_python() -> None:
    assert resource_keys("vision_solve_captcha", {}) == ("browser:default", "vision")
    assert resource_keys("captcha_driver", {}) == ("browser:default", "vision")
    assert resource_keys("mail_wait_verification", {"address": "a@b.c"}) == ("mail:a@b.c",)
    assert resource_keys("sandbox_run_python", {}) == ()
    assert resource_keys("sandbox_run_python", {"script_path": "x.py"}) == ("py:x.py",)


@pytest.mark.asyncio
async def test_independent_nodes_run_concurrently_and_keep_order() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_snapshot", {"browser_id": "b1"}),
            FakeCall("b", "browser_snapshot", {"browser_id": "b2"}),
        ]
    )
    peak = 0
    active = 0

    async def runner(node):
        nonlocal peak, active
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return node.id

    result = await ToolDagScheduler(nodes, runner).run()
    assert peak == 2
    assert [n.id for n in result] == ["a", "b"]
    assert all(n.state is NodeState.SUCCEEDED for n in result)


@pytest.mark.asyncio
async def test_failure_cancels_ordinary_descendants() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "sandbox_fs", {"action": "write", "path": "x.txt"}),
            FakeCall("b", "sandbox_fs", {"action": "write", "path": "x.txt"}),
            FakeCall("c", "sandbox_fs", {"action": "write", "path": "x.txt"}),
        ]
    )
    ran: list[str] = []

    async def runner(node):
        ran.append(node.id)
        if node.id == "a":
            raise RuntimeError("boom")
        return node.id

    result = await ToolDagScheduler(nodes, runner).run()
    states = {n.id: n.state for n in result}
    assert states == {"a": NodeState.FAILED, "b": NodeState.CANCELLED, "c": NodeState.CANCELLED}
    assert ran == ["a"]


@pytest.mark.asyncio
async def test_all_settled_join_still_runs_after_failure() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_snapshot", {"browser_id": "b1"}),
            FakeCall("b", "browser_snapshot", {"browser_id": "b2"}),
            FakeCall(
                "join",
                "sandbox_fs",
                {"action": "write", "path": "summary.txt", "_depends_on": ["a", "b"], "_join": "all_settled"},
            ),
        ]
    )

    async def runner(node):
        if node.id == "a":
            raise RuntimeError("branch a died")
        return node.id

    result = await ToolDagScheduler(nodes, runner).run()
    states = {n.id: n.state for n in result}
    assert states["a"] is NodeState.FAILED
    assert states["b"] is NodeState.SUCCEEDED
    assert states["join"] is NodeState.SUCCEEDED


@pytest.mark.asyncio
async def test_all_succeeded_join_is_cancelled_on_failure() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "browser_snapshot", {"browser_id": "b1"}),
            FakeCall("b", "browser_snapshot", {"browser_id": "b2"}),
            FakeCall(
                "join",
                "sandbox_fs",
                {"action": "write", "path": "summary.txt", "_depends_on": ["a", "b"]},
            ),
        ]
    )

    async def runner(node):
        if node.id == "b":
            raise RuntimeError("branch b died")
        return node.id

    result = await ToolDagScheduler(nodes, runner).run()
    states = {n.id: n.state for n in result}
    assert states["b"] is NodeState.FAILED
    assert states["join"] is NodeState.CANCELLED


@pytest.mark.asyncio
async def test_cancel_flag_stops_before_start() -> None:
    nodes = build_dag([FakeCall("a", "browser_snapshot", {"browser_id": "b1"})])
    ran: list[str] = []

    async def runner(node):
        ran.append(node.id)
        return node.id

    result = await ToolDagScheduler(nodes, runner, is_cancelled=lambda: True).run()
    assert result[0].state is NodeState.CANCELLED
    assert ran == []


@pytest.mark.asyncio
async def test_cancelling_scheduler_cancels_and_awaits_running_nodes() -> None:
    nodes = build_dag([FakeCall("a", "browser_snapshot", {})])
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def runner(node):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    task = asyncio.create_task(ToolDagScheduler(nodes, runner).run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert nodes[0].state is NodeState.CANCELLED


@pytest.mark.asyncio
async def test_error_result_cancels_descendants() -> None:
    nodes = build_dag(
        [
            FakeCall("a", "sandbox_fs", {"path": "same"}),
            FakeCall("b", "sandbox_fs", {"path": "same"}),
        ]
    )

    async def runner(node):
        return {"error": "failed"}

    result = await ToolDagScheduler(nodes, runner, is_success=lambda value: not value.get("error")).run()
    assert result[0].state is NodeState.FAILED
    assert result[1].state is NodeState.CANCELLED


@pytest.mark.asyncio
async def test_single_node_and_empty_list() -> None:
    assert await ToolDagScheduler([], lambda n: asyncio.sleep(0)).run() == []

    nodes = build_dag([FakeCall("only", "browser_snapshot", {})])

    async def runner(node):
        return "vp"

    result = await ToolDagScheduler(nodes, runner).run()
    assert result[0].result == "vp"

"""Dependency-aware scheduling for the tool calls of one assistant turn.

The model emits a flat list of tool calls per turn. Some are independent (different
`browser_id`, different files) and should run concurrently; others must be ordered
(a `browser_goto` before the `browser_click` that follows it, a proxy slot before the
request that uses it). Previously the orchestrator only had a binary choice: all
parallel when the calls happened to use distinct browser ids, or strictly sequential.

This module builds a small DAG from the calls themselves:

* Two calls touching the same resource (`browser:<id>`, `fs:<path>`, ...) get an
  implicit edge in source order, so they serialize without the caller saying so.
* The model may also declare explicit ordering. `_depends_on` (a list of call ids)
  is stripped before the tool sees its arguments and always wins over inference.
* A failed node cancels its ordinary descendants (`allSucceeded`). A join declared
  with `allSettled` still runs, receiving the failed parents' results, so one dead
  branch does not take the whole turn down with it.

Only the standard library is used, so the scheduler is testable without a sandbox.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Sequence


class DependencyPolicy(str, Enum):
    """When a node becomes ready relative to its parents."""

    ALL_SUCCEEDED = "all_succeeded"
    ALL_SETTLED = "all_settled"


class NodeState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Tools that own a Camoufox instance / protocol cookie jar keyed by browser_id.
_BROWSER_TOOLS = {
    "browser_open_session",
    "browser_close_session",
    "browser_goto",
    "browser_new_tab",
    "browser_list_tabs",
    "browser_switch_tab",
    "browser_close_tab",
    "browser_snapshot",
    "browser_click",
    "browser_type",
    "browser_press_key",
    "browser_scroll",
    "browser_export_artifacts",
    "protocol_http_request",
    "proxy_allocate_slot",
    "captcha_driver",
    "captcha_solve_external",
    "vision_solve_captcha",
    "browser_wait_for_human",
}

# Tools that read/write the shared screen or a single mailbox must not interleave.
_EXCLUSIVE_TOOLS = {
    "browser_wait_for_human",
    "browser_export_artifacts",
    "result_read",
}


def normalize_browser_id(raw: Any) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(raw or "").strip())
    cleaned = cleaned.strip("_-")[:20]
    return cleaned if cleaned and cleaned.lower() != "default" else "default"


def resource_keys(tool: str, arguments: dict[str, Any]) -> tuple[str, ...]:
    """Resource identifiers a call holds while it runs.

    Calls sharing a key are serialized in source order. Keys are deliberately coarse
    (per browser instance, per file path); finer locking buys little here.
    """
    args = arguments or {}
    keys: list[str] = []
    if tool in _BROWSER_TOOLS:
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
    if tool == "identity_generate" and not str(args.get("country_code") or "").strip():
        # Wait for any proxy_allocate_slot on the same browser_id so exit IP geo_profile is populated.
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
    if tool in ("captcha_driver", "vision_solve_captcha"):
        # Both drive the same visual surface and the same vision provider.
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
        keys.append("vision")
    if tool == "captcha_solve_external":
        # Serialize per browser (token injection) and per external solver account.
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
        keys.append("captcha:yescaptcha")
    if tool in ("mail_lease_address", "mail_wait_verification"):
        keys.append(f"mail:{str(args.get('address') or args.get('mailbox') or 'default')}")
    if tool in _EXCLUSIVE_TOOLS:
        keys.append("exclusive")
    if tool == "sandbox_fs":
        path = str(args.get("path") or "").strip()
        if path:
            keys.append(f"fs:{path.lstrip('/')}")
    if tool == "sandbox_run_python":
        path = str(args.get("script_path") or "").strip()
        # `code_runner` writes each ad-hoc snippet to its own unique temp file, so calls
        # without a script path do not collide. Two calls that name the same script still
        # serialize, since they would rewrite the same file.
        if path:
            keys.append(f"py:{path.lstrip('/')}")
    if tool == "source_propose_code":
        sp = str(args.get("sandbox_path") or "").strip()
        if sp:
            keys.append(f"fs:{sp.lstrip('/')}")
    return tuple(dict.fromkeys(keys))


def serialization_keys(tool: str, arguments: dict[str, Any]) -> tuple[str, ...]:
    """Ordering-only mutex keys.

    Calls sharing a serialization key wait for the prior holder to reach any terminal state
    (succeeded, failed, or cancelled) before starting, without inheriting failure cancellation.
    """
    args = arguments or {}
    keys: list[str] = []
    if tool in ("vault_propose_credential", "document_propose_archive", "source_propose_code"):
        pkind = (
            "credential"
            if tool == "vault_propose_credential"
            else ("source_code" if tool == "source_propose_code" else "document")
        )
        psite = str(args.get("site") or "").strip().lower() or "default"
        keys.append(f"proposal:{pkind}:{psite}")
        rep = str(args.get("replace_proposal_id") or "").strip()
        if rep:
            keys.append(f"proposal:id:{rep}")
    return tuple(dict.fromkeys(keys))


@dataclass
class ToolNode:
    id: str
    tool: str
    arguments: dict[str, Any]
    index: int
    depends_on: list[str] = field(default_factory=list)
    ordered_after: list[str] = field(default_factory=list)
    policy: DependencyPolicy = DependencyPolicy.ALL_SUCCEEDED
    keys: tuple[str, ...] = ()
    order_keys: tuple[str, ...] = ()
    state: NodeState = NodeState.QUEUED
    result: Any = None
    error: BaseException | None = None
    started_at: float = 0.0
    ended_at: float = 0.0

    @property
    def terminal(self) -> bool:
        return self.state in (NodeState.SUCCEEDED, NodeState.FAILED, NodeState.CANCELLED)


def _explicit_deps(arguments: dict[str, Any]) -> tuple[list[str], DependencyPolicy]:
    raw = arguments.get("_depends_on")
    deps: list[str] = []
    if isinstance(raw, str):
        deps = [raw]
    elif isinstance(raw, (list, tuple)):
        deps = [str(x) for x in raw if str(x).strip()]
    policy = DependencyPolicy.ALL_SUCCEEDED
    if str(arguments.get("_join") or "").strip().lower() in ("all_settled", "allsettled", "settled"):
        policy = DependencyPolicy.ALL_SETTLED
    return deps, policy


def build_dag(tool_calls: Sequence[Any]) -> list[ToolNode]:
    """Infer ordering edges for one turn's calls.

    Explicit `_depends_on` is honored as given. Without it, a call depends on the
    previous call that shares any of its resource keys. The directive keys are
    removed from the arguments the tool will receive.
    """
    nodes: list[ToolNode] = []
    last_holder: dict[str, str] = {}
    last_order_holder: dict[str, str] = {}
    by_id: dict[str, ToolNode] = {}
    last_barrier = ""

    for idx, call in enumerate(tool_calls):
        raw_args = dict(getattr(call, "arguments", None) or {})
        explicit, policy = _explicit_deps(raw_args)
        raw_args.pop("_depends_on", None)
        raw_args.pop("_join", None)

        node = ToolNode(
            id=str(getattr(call, "id", "") or f"call_{idx}"),
            tool=str(getattr(call, "name", "") or ""),
            arguments=raw_args,
            index=idx,
            policy=policy,
        )
        node.keys = resource_keys(node.tool, raw_args)
        node.order_keys = serialization_keys(node.tool, raw_args)

        dependencies = list(explicit)
        if last_barrier and last_barrier not in dependencies:
            dependencies.append(last_barrier)
        for key in node.keys:
            holder = last_holder.get(key)
            if holder and holder not in dependencies:
                dependencies.append(holder)
        node.depends_on = dependencies

        ordered_after: list[str] = []
        for okey in node.order_keys:
            holder = last_order_holder.get(okey)
            if holder and holder not in dependencies and holder not in ordered_after:
                ordered_after.append(holder)
        node.ordered_after = ordered_after

        for key in node.keys:
            last_holder[key] = node.id
        for okey in node.order_keys:
            last_order_holder[okey] = node.id
        if node.tool in {"task_checkpoint", "task_validate"}:
            for prior in nodes:
                if prior.id != node.id and prior.id not in node.depends_on:
                    node.depends_on.append(prior.id)
            last_barrier = node.id
        nodes.append(node)
        by_id[node.id] = node

    ids = [node.id for node in nodes]
    if len(ids) != len(set(ids)):
        raise ValueError("Tool call ids must be unique within a turn")
    known_ids = set(ids)
    for node in nodes:
        all_parents = (*node.depends_on, *node.ordered_after)
        unknown = [parent for parent in all_parents if parent not in known_ids]
        if unknown:
            raise ValueError(f"Tool call {node.id} depends on unknown call id(s): {', '.join(unknown)}")
        if node.id in all_parents:
            raise ValueError(f"Tool call {node.id} cannot depend on itself")

    _validate_acyclic(nodes)
    return nodes


def _validate_acyclic(nodes: Sequence[ToolNode]) -> None:
    by_id = {node.id: node for node in nodes}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(call_id: str) -> None:
        if call_id in visiting:
            raise ValueError(f"Tool call dependencies contain a cycle at {call_id}")
        if call_id in visited:
            return
        visiting.add(call_id)
        node = by_id[call_id]
        for parent_id in (*node.depends_on, *node.ordered_after):
            visit(parent_id)
        visiting.remove(call_id)
        visited.add(call_id)

    for node in nodes:
        visit(node.id)


def _children(nodes: Iterable[ToolNode]) -> dict[str, list[ToolNode]]:
    kids: dict[str, list[ToolNode]] = {}
    for node in nodes:
        for parent in node.depends_on:
            kids.setdefault(parent, []).append(node)
    return kids


class ToolDagScheduler:
    """Runs a node list respecting dependencies, with branch-local cancellation."""

    def __init__(
        self,
        nodes: Sequence[ToolNode],
        runner: Callable[[ToolNode], Awaitable[Any]],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        is_success: Callable[[Any], bool] | None = None,
    ) -> None:
        self.nodes = list(nodes)
        self.by_id = {n.id: n for n in self.nodes}
        self.runner = runner
        self._is_cancelled = is_cancelled or (lambda: False)
        self._is_success = is_success or (lambda _result: True)
        self._kids = _children(self.nodes)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._done: asyncio.Event = asyncio.Event()
        self._settled = False

    # -- state transitions -------------------------------------------------

    def _cancel_branch(self, node: ToolNode, *, include_joins: bool) -> None:
        for child in self._kids.get(node.id, []):
            if child.terminal or child.state is NodeState.RUNNING:
                continue
            if child.policy is DependencyPolicy.ALL_SETTLED and not include_joins:
                continue
            child.state = NodeState.CANCELLED
            self._cancel_branch(child, include_joins=include_joins)

    def _parents_settled(self, node: ToolNode, *, succeeded_only: bool) -> bool:
        for parent_id in node.depends_on:
            parent = self.by_id.get(parent_id)
            if parent is None or not parent.terminal:
                return False
            if succeeded_only and parent.state is not NodeState.SUCCEEDED:
                return False
        for parent_id in node.ordered_after:
            parent = self.by_id.get(parent_id)
            if parent is None or not parent.terminal:
                return False
        return True

    def _ready(self) -> list[ToolNode]:
        ready: list[ToolNode] = []
        for node in self.nodes:
            if node.state is not NodeState.QUEUED:
                continue
            succeeded_only = node.policy is DependencyPolicy.ALL_SUCCEEDED
            if self._parents_settled(node, succeeded_only=succeeded_only):
                ready.append(node)
        # Source order keeps tool messages in the order the model wrote them.
        ready.sort(key=lambda n: n.index)
        return ready

    # -- execution ---------------------------------------------------------

    async def _run_node(self, node: ToolNode) -> None:
        node.started_at = time.perf_counter()
        try:
            if self._is_cancelled():
                node.state = NodeState.CANCELLED
                self._cancel_branch(node, include_joins=False)
                return
            node.result = await self.runner(node)
            node.state = NodeState.SUCCEEDED if self._is_success(node.result) else NodeState.FAILED
            if node.state is NodeState.FAILED:
                self._cancel_branch(node, include_joins=False)
        except asyncio.CancelledError:
            node.state = NodeState.CANCELLED
            self._cancel_branch(node, include_joins=False)
        except BaseException as exc:  # noqa: BLE001 - surfaced through node.error
            node.error = exc
            node.state = NodeState.FAILED
            # An `allSettled` join is explicitly allowed to observe the failure.
            self._cancel_branch(node, include_joins=False)
        finally:
            node.ended_at = time.perf_counter()
            self._tasks.pop(node.id, None)
            self._kick()

    def _should_settle(self, progressed: bool) -> bool:
        if progressed or self._tasks:
            return False
        return all(n.terminal for n in self.nodes)

    def _kick(self) -> None:
        if self._settled:
            return
        progressed = False
        for node in self._ready():
            node.state = NodeState.RUNNING  # claim synchronously; avoids double scheduling
            progressed = True
            self._tasks[node.id] = asyncio.create_task(self._run_node(node))
        if not self._should_settle(progressed):
            return
        self._cancel_orphans()
        self._settled = True
        self._done.set()

    def _cancel_orphans(self) -> None:
        """Nodes that can never become ready are dropped instead of hanging the turn."""
        for node in self.nodes:
            if node.state is not NodeState.QUEUED:
                continue
            parents = [self.by_id.get(p) for p in (*node.depends_on, *node.ordered_after)]
            if any(p is None for p in parents):
                node.state = NodeState.CANCELLED
                continue
            if all(p.terminal for p in parents):  # type: ignore[union-attr]
                node.state = NodeState.CANCELLED

    async def run(self) -> list[ToolNode]:
        if not self.nodes:
            return []
        self._done.clear()
        self._kick()
        try:
            await self._done.wait()
        except asyncio.CancelledError:
            self._settled = True
            tasks = list(self._tasks.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for node in self.nodes:
                if node.state in (NodeState.RUNNING, NodeState.QUEUED):
                    node.state = NodeState.CANCELLED
                    node.ended_at = time.perf_counter()
            raise
        return sorted(self.nodes, key=lambda n: n.index)


def preview_edges(nodes: Sequence[ToolNode]) -> list[dict[str, Any]]:
    """Flat description of the graph, for logs and tests."""
    return [
        {
            "id": n.id,
            "tool": n.tool,
            "depends_on": list(n.depends_on),
            "ordered_after": list(n.ordered_after),
            "policy": n.policy.value,
            "resources": list(n.keys),
        }
        for n in nodes
    ]

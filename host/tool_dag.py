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
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Sequence

DEFAULT_MAX_CONCURRENCY = 6
DEFAULT_CATEGORY_LIMITS: dict[str, int] = {
    "http_read": 6,
    "rea": 2,
    "vision_captcha": 2,
    "fs_write": 4,
}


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


# Tools that own a Camoucat instance / protocol cookie jar keyed by browser_id.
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
    "browser_drag",
    "browser_type",
    "browser_act_batch",
    "browser_press_key",
    "browser_scroll",
    "browser_export_artifacts",
    "browser_save_profile",
    "browser_search_network",
    "protocol_http_request",
    "proxy_allocate_slot",
    "captcha_driver",
    "captcha_solve_external",
    "vision_solve_captcha",
    "judge_captcha",
    "browser_wait_for_human",
}

# Tools that read/write the shared screen or export shared browser artifacts must not interleave.
_EXCLUSIVE_TOOLS = {
    "browser_wait_for_human",
    "browser_export_artifacts",
}


def normalize_browser_id(raw: Any) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(raw or "").strip())
    cleaned = cleaned.strip("_-")[:20]
    return cleaned if cleaned and cleaned.lower() != "default" else "default"


def _normalize_fs_key(raw: Any) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/sandbox/"):
        text = text[len("/sandbox/"):]
    elif text.startswith("sandbox/"):
        text = text[len("sandbox/"):]
    parts = [p for p in text.lstrip("/").split("/") if p and p != "."]
    return "/".join(parts)


_APPROVAL_TOOLS = frozenset(
    {
        "vault_reference",
        "vault_totp_code",
        "vault_card_cvv",
        "document_reference",
        "source_reference",
    }
)

_REA_ANALYSIS_TOOLS = frozenset(
    {
        "rea_inspect_har_capture",
        "rea_analyze_js_bundle",
        "rea_call_any_tool",
        "rea_build_agent_env",
    }
)

_REA_PATH_KEYS = (
    "input_path",
    "capture_path",
    "har_path",
    "output_dir",
    "path",
    "file_path",
    "bundle_path",
    "target",
)


def _extract_rea_fs_paths(raw_args: dict[str, Any]) -> list[str]:
    found: list[str] = []

    def _collect(mapping: Any) -> None:
        if not isinstance(mapping, dict):
            return
        for key in _REA_PATH_KEYS:
            rp = _normalize_fs_key(mapping.get(key))
            if rp and rp not in found:
                found.append(rp)
        src_paths = mapping.get("source_paths")
        if isinstance(src_paths, (list, tuple)):
            for item in src_paths:
                rp = _normalize_fs_key(item)
                if rp and rp not in found:
                    found.append(rp)

    _collect(raw_args)
    nested = raw_args.get("arguments")
    if isinstance(nested, dict):
        _collect(nested)
    return found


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
    if tool in ("captcha_driver", "vision_solve_captcha", "judge_captcha"):
        # Both drive the same visual surface and the same vision provider.
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
        keys.append("vision")
    if tool == "captcha_solve_external":
        # Serialize per browser (token injection) and per external solver account.
        keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
        keys.append("captcha:yescaptcha")
    if tool in ("mail_lease_address", "mail_wait_verification"):
        mail_target = (
            str(args.get("email") or args.get("address") or args.get("mailbox") or "default").strip().lower()
            or "default"
        )
        keys.append(f"mail:{mail_target}")
    if tool in _EXCLUSIVE_TOOLS:
        keys.append("exclusive")
    if tool == "sandbox_fs":
        path = _normalize_fs_key(args.get("path"))
        if path:
            keys.append(f"fs:{path}")
    if tool == "protocol_http_request":
        save_path = _normalize_fs_key(args.get("save_to_path"))
        if save_path:
            keys.append(f"fs:{save_path}")
    if tool in ("sandbox_run_python", "workflow_run_batch"):
        path = _normalize_fs_key(args.get("script_path"))
        # `code_runner` writes each ad-hoc snippet to its own unique temp file, so calls
        # without a script path do not collide. Two calls that name the same script still
        # serialize, since they would rewrite the same file.
        if path:
            keys.append(f"py:{path}")
        if tool == "workflow_run_batch":
            keys.append("exclusive")
        elif bool(args.get("use_active_proxy")):
            keys.append(f"browser:{normalize_browser_id(args.get('browser_id'))}")
    if tool == "source_propose_code":
        sp = _normalize_fs_key(args.get("sandbox_path"))
        if sp:
            keys.append(f"fs:{sp}")
    if tool in ("subagent_spawn", "subagent_send", "subagent_stop"):
        sname = str(args.get("name") or "").strip().lower()
        if sname:
            keys.append(f"subagent:{sname}")
    if tool == "subagent_wait":
        raw_names = args.get("names")
        names = [raw_names] if isinstance(raw_names, str) else (raw_names if isinstance(raw_names, list) else [])
        for raw_name in names:
            sname = str(raw_name or "").strip().lower()
            if sname:
                keys.append(f"subagent:{sname}")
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
    if tool in _APPROVAL_TOOLS:
        keys.append("approval:reference")
    return tuple(dict.fromkeys(keys))


_VISION_CAPTCHA_TOOLS = frozenset(
    {
        "vision_solve_captcha",
        "judge_captcha",
        "captcha_driver",
        "captcha_solve_external",
    }
)

_HTTP_READ_TOOLS = frozenset(
    {
        "protocol_http_request",
        "document_search",
        "document_reference",
        "vault_search",
        "source_search",
        "source_reference",
        "result_read",
        "browser_search_network",
        "browser_list_tabs",
        "password_generate",
        "identity_generate",
    }
)


def tool_concurrency_category(tool: str, arguments: dict[str, Any] | None = None) -> str:
    """Classify a tool call into a bounded concurrency pool category."""
    name = str(tool or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    if name in _REA_ANALYSIS_TOOLS or name == "rea_inspect_evidence_view":
        return "rea"
    if name in _VISION_CAPTCHA_TOOLS:
        return "vision_captcha"
    if name in ("sandbox_run_python", "workflow_run_batch"):
        return "fs_write"
    if name == "sandbox_fs":
        action = str(args.get("action") or args.get("op") or "read").strip().lower()
        return "fs_write" if action in {"write", "append", "delete", "remove", "mkdir"} else "http_read"
    if name in _HTTP_READ_TOOLS:
        return "http_read"
    return "general"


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
    category: str = "general"
    state: NodeState = NodeState.QUEUED
    result: Any = None
    error: BaseException | None = None
    ready_at: float = 0.0
    started_at: float = 0.0
    ended_at: float = 0.0

    @property
    def terminal(self) -> bool:
        return self.state in (NodeState.SUCCEEDED, NodeState.FAILED, NodeState.CANCELLED)

    @property
    def queue_wait_ms(self) -> float:
        if self.ready_at > 0 and self.started_at >= self.ready_at:
            return round((self.started_at - self.ready_at) * 1000.0, 1)
        return 0.0

    @property
    def run_ms(self) -> float:
        if self.started_at > 0 and self.ended_at >= self.started_at:
            return round((self.ended_at - self.started_at) * 1000.0, 1)
        return 0.0


def _explicit_deps(arguments: dict[str, Any]) -> tuple[list[str], DependencyPolicy]:
    raw = arguments.get("_depends_on")
    deps: list[str] = []
    if isinstance(raw, str):
        deps = [raw]
    elif isinstance(raw, (list, tuple)):
        deps = [str(x) for x in raw if str(x).strip()]
    raw_join = str(arguments.get("_join") or "").strip().lower()
    policy = DependencyPolicy.ALL_SUCCEEDED
    if raw_join in ("all_settled", "allsettled", "settled"):
        policy = DependencyPolicy.ALL_SETTLED
    return deps, policy


_FS_MUTATING_ACTIONS = frozenset(
    {
        "write",
        "append",
        "create",
        "edit",
        "replace",
        "overwrite",
        "save",
        "delete",
        "remove",
        "rm",
        "mkdir",
        "move",
        "rename",
    }
)


def _is_file_writer_call(tool_name: str, raw_args: dict[str, Any]) -> bool:
    if tool_name == "browser_export_artifacts":
        return True
    if tool_name == "protocol_http_request":
        return bool(_normalize_fs_key(raw_args.get("save_to_path")))
    if tool_name == "sandbox_fs":
        action = str(raw_args.get("action") or raw_args.get("op") or "read").strip().lower()
        return action in _FS_MUTATING_ACTIONS
    return False


def _subagent_wait_names_empty(raw_args: dict[str, Any]) -> bool:
    raw_names = raw_args.get("names")
    if raw_names is None:
        return True
    if isinstance(raw_names, str):
        return not raw_names.strip()
    if isinstance(raw_names, list):
        return not any(str(n or "").strip() for n in raw_names)
    return True


def build_dag(tool_calls: Sequence[Any]) -> list[ToolNode]:
    """Infer ordering edges for one turn's calls.

    Explicit `_depends_on` is honored as given. Without it, a call depends on the
    previous call that shares any of its resource keys. Cross-tool file/artifact
    dependencies (`sandbox_fs` <-> `sandbox_run_python`, `browser_export_artifacts`
    -> `rea_*`, file writers -> `subagent_spawn`/`subagent_send`, and subagent
    mutators -> `subagent_wait()`/`subagent_list`) are also inferred so writes
    settle before reads/executions. The directive keys are removed from the
    arguments the tool will receive.
    """
    nodes: list[ToolNode] = []
    last_holder: dict[str, str] = {}
    last_order_holder: dict[str, str] = {}
    by_id: dict[str, ToolNode] = {}
    last_barrier = ""
    last_artifact_export = ""
    subagent_mutators: list[str] = []
    file_writers: list[str] = []

    for idx, call in enumerate(tool_calls):
        raw_args = dict(getattr(call, "arguments", None) or {})
        explicit, policy = _explicit_deps(raw_args)
        raw_args.pop("_depends_on", None)
        raw_args.pop("_join", None)

        tool_name = str(getattr(call, "name", "") or "")
        node = ToolNode(
            id=str(getattr(call, "id", "") or f"call_{idx}"),
            tool=tool_name,
            arguments=raw_args,
            index=idx,
            policy=policy,
            category=tool_concurrency_category(tool_name, raw_args),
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

        # Cross-tool file hazard edges: writing a script via `sandbox_fs` / `protocol_http_request`
        # must complete before `sandbox_run_python` / `workflow_run_batch` runs that exact path (and vice versa).
        if node.tool in ("sandbox_run_python", "workflow_run_batch"):
            sp = _normalize_fs_key(raw_args.get("script_path"))
            if sp:
                fs_holder = last_holder.get(f"fs:{sp}")
                if fs_holder and fs_holder not in dependencies:
                    dependencies.append(fs_holder)
        elif node.tool in ("sandbox_fs", "source_propose_code", "protocol_http_request"):
            if node.tool == "sandbox_fs":
                fp = _normalize_fs_key(raw_args.get("path"))
            elif node.tool == "source_propose_code":
                fp = _normalize_fs_key(raw_args.get("sandbox_path"))
            else:
                fp = _normalize_fs_key(raw_args.get("save_to_path"))
            if fp:
                py_holder = last_holder.get(f"py:{fp}")
                if py_holder and py_holder not in dependencies:
                    dependencies.append(py_holder)
        elif node.tool in _REA_ANALYSIS_TOOLS:
            if last_artifact_export and last_artifact_export not in dependencies:
                dependencies.append(last_artifact_export)
            for rp in _extract_rea_fs_paths(raw_args):
                exact_holder = last_holder.get(f"fs:{rp}")
                if exact_holder and exact_holder not in dependencies:
                    dependencies.append(exact_holder)
                rp_prefix = f"{rp}/"
                for k, holder_id in last_holder.items():
                    if not k.startswith("fs:"):
                        continue
                    held_path = k[3:]
                    if held_path.startswith(rp_prefix) or rp.startswith(f"{held_path}/"):
                        if holder_id and holder_id not in dependencies:
                            dependencies.append(holder_id)

        node.depends_on = dependencies

        ordered_after: list[str] = []
        for okey in node.order_keys:
            holder = last_order_holder.get(okey)
            if holder and holder not in dependencies and holder not in ordered_after:
                ordered_after.append(holder)
        # Ensure teammates never race prior file writes from Lead in the same turn,
        # while keeping multiple `subagent_spawn` calls completely parallel with each other.
        if node.tool in ("subagent_spawn", "subagent_send"):
            for writer_id in file_writers:
                if writer_id not in dependencies and writer_id not in ordered_after:
                    ordered_after.append(writer_id)
        # Ensure `subagent_wait` (all) and `subagent_list` observe prior spawn/send/stop calls.
        if node.tool == "subagent_list" or (node.tool == "subagent_wait" and _subagent_wait_names_empty(raw_args)):
            for mut_id in subagent_mutators:
                if mut_id not in dependencies and mut_id not in ordered_after:
                    ordered_after.append(mut_id)
        node.ordered_after = ordered_after

        for key in node.keys:
            last_holder[key] = node.id
        for okey in node.order_keys:
            last_order_holder[okey] = node.id
        if node.tool == "browser_export_artifacts":
            last_artifact_export = node.id
        if _is_file_writer_call(node.tool, raw_args):
            file_writers.append(node.id)
        if node.tool in ("subagent_spawn", "subagent_send", "subagent_stop"):
            subagent_mutators.append(node.id)
        if node.tool in {"task_plan", "task_checkpoint", "task_validate"}:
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
    """Runs a node list respecting dependencies, bounded concurrency, and branch-local cancellation."""

    def __init__(
        self,
        nodes: Sequence[ToolNode],
        runner: Callable[[ToolNode], Awaitable[Any]],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        is_success: Callable[[Any], bool] | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        category_limits: Mapping[str, int] | None = None,
    ) -> None:
        self.nodes = list(nodes)
        self.by_id = {n.id: n for n in self.nodes}
        self.runner = runner
        self._is_cancelled = is_cancelled or (lambda: False)
        self._is_success = is_success or (lambda _result: True)
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        merged_limits = dict(DEFAULT_CATEGORY_LIMITS)
        if category_limits:
            for k, v in category_limits.items():
                merged_limits[str(k)] = max(1, int(v))
        self.category_limits = merged_limits
        self._global_sem: asyncio.Semaphore | None = None
        self._category_sems: dict[str, asyncio.Semaphore] = {}
        self._kids = _children(self.nodes)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._done: asyncio.Event = asyncio.Event()
        self._settled = False
        self._active_count = 0
        self.peak_concurrency = 0
        self.peak_by_category: dict[str, int] = {}
        self._active_by_category: dict[str, int] = {}

    def _ensure_semaphores(self) -> None:
        if self._global_sem is None:
            self._global_sem = asyncio.Semaphore(self.max_concurrency)
        for cat, limit in self.category_limits.items():
            if cat not in self._category_sems:
                self._category_sems[cat] = asyncio.Semaphore(min(max(1, limit), self.max_concurrency))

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
        node.ready_at = time.perf_counter()
        self._ensure_semaphores()
        cat = node.category or tool_concurrency_category(node.tool, node.arguments)
        cat_sem = self._category_sems.get(cat)
        global_sem = self._global_sem
        assert global_sem is not None

        # Strict 2-level acquisition order: category semaphore first, then global semaphore.
        # Prevents a saturated category (e.g. REA limit=2) from holding global permits needed by other pools.
        cat_acquired = False
        global_acquired = False
        counted_active = False
        try:
            if self._is_cancelled():
                node.started_at = time.perf_counter()
                node.state = NodeState.CANCELLED
                self._cancel_branch(node, include_joins=False)
                return
            if cat_sem is not None:
                await cat_sem.acquire()
                cat_acquired = True
            await global_sem.acquire()
            global_acquired = True

            node.started_at = time.perf_counter()
            if self._is_cancelled():
                node.state = NodeState.CANCELLED
                self._cancel_branch(node, include_joins=False)
                return

            self._active_count += 1
            self._active_by_category[cat] = self._active_by_category.get(cat, 0) + 1
            counted_active = True
            if self._active_count > self.peak_concurrency:
                self.peak_concurrency = self._active_count
            if self._active_by_category[cat] > self.peak_by_category.get(cat, 0):
                self.peak_by_category[cat] = self._active_by_category[cat]

            node.result = await self.runner(node)
            node.state = NodeState.SUCCEEDED if self._is_success(node.result) else NodeState.FAILED
            if node.state is NodeState.FAILED:
                self._cancel_branch(node, include_joins=False)
        except asyncio.CancelledError:
            if node.started_at <= 0:
                node.started_at = time.perf_counter()
            node.state = NodeState.CANCELLED
            self._cancel_branch(node, include_joins=False)
        except BaseException as exc:  # noqa: BLE001 - surfaced through node.error
            if node.started_at <= 0:
                node.started_at = time.perf_counter()
            node.error = exc
            node.state = NodeState.FAILED
            # An `allSettled` join is explicitly allowed to observe the failure.
            self._cancel_branch(node, include_joins=False)
        finally:
            if counted_active:
                self._active_count = max(0, self._active_count - 1)
                self._active_by_category[cat] = max(0, self._active_by_category.get(cat, 1) - 1)
            if global_acquired:
                global_sem.release()
            if cat_acquired and cat_sem is not None:
                cat_sem.release()
            node.ended_at = time.perf_counter()
            self._tasks.pop(node.id, None)
            self._kick()

    def stats(self) -> dict[str, Any]:
        """Return concurrency and timing summary for the completed DAG batch."""
        queue_waits = [n.queue_wait_ms for n in self.nodes if n.ready_at > 0 and n.started_at > 0]
        run_times = [n.run_ms for n in self.nodes if n.started_at > 0 and n.ended_at > 0]
        return {
            "node_count": len(self.nodes),
            "max_concurrency": self.max_concurrency,
            "peak_concurrency": self.peak_concurrency,
            "peak_by_category": dict(self.peak_by_category),
            "total_queue_wait_ms": round(sum(queue_waits), 1),
            "max_queue_wait_ms": round(max(queue_waits, default=0.0), 1),
            "total_run_ms": round(sum(run_times), 1),
        }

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
        if not progressed and not self._tasks and not all(n.terminal for n in self.nodes):
            self._cancel_orphans()
            for node in self._ready():
                node.state = NodeState.RUNNING
                progressed = True
                self._tasks[node.id] = asyncio.create_task(self._run_node(node))
        if not self._should_settle(progressed):
            return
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
        self._ensure_semaphores()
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
    """Flat description of the graph (including parallel execution wave), for logs, UI, and tests."""
    by_id = {n.id: n for n in nodes}
    waves: dict[str, int] = {}

    def _wave_of(node_id: str, visiting: set[str] | None = None) -> int:
        if node_id in waves:
            return waves[node_id]
        node = by_id.get(node_id)
        if node is None:
            return 0
        seen = set(visiting) if visiting else set()
        if node_id in seen:
            return 0
        seen.add(node_id)
        parents = (*node.depends_on, *node.ordered_after)
        w = (max((_wave_of(pid, seen) for pid in parents if pid in by_id), default=-1) + 1) if parents else 0
        waves[node_id] = w
        return w

    return [
        {
            "id": n.id,
            "tool": n.tool,
            "depends_on": list(n.depends_on),
            "ordered_after": list(n.ordered_after),
            "policy": n.policy.value,
            "resources": list(n.keys),
            "wave": _wave_of(n.id),
        }
        for n in nodes
    ]

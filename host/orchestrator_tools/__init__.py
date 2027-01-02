"""Modular domain-dispatched tool handlers for AgentOrchestrator._execute_tool."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from ..orchestrator_models import ActiveRunState


@dataclass(slots=True)
class ToolExecContext:
    """Per-invocation context resolved by AgentOrchestrator._execute_tool."""

    name: str
    tool_call_id: str = ""
    bid: str = "default"
    sid: str = ""
    sandbox_scope_id: str = ""
    sandbox_sid: str = ""
    had_vault_handle: bool = False
    cvv_used_pairs: list[tuple[str, str]] = field(default_factory=list)
    target_ctx: dict[str, Any] | None = None


ToolHandler = Callable[
    ["AgentOrchestrator", "ActiveRunState", dict[str, Any], ToolExecContext],
    Awaitable[Any],
]

# Subagent lifecycle tools run immediately after policy checks, before vault
# handle resolution and watchdog placeholder restoration.
PRE_RESOLUTION_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "subagent_spawn",
        "subagent_wait",
        "subagent_list",
        "subagent_send",
        "subagent_stop",
    }
)


def build_tool_registry(
    domain_registries: dict[str, dict[str, ToolHandler]],
) -> dict[str, ToolHandler]:
    """Merge per-domain handler maps into an O(1) registry, rejecting duplicates."""
    merged: dict[str, ToolHandler] = {}
    owners: dict[str, str] = {}
    for domain, handlers in domain_registries.items():
        for tool_name, handler in handlers.items():
            if tool_name in merged:
                raise RuntimeError(
                    f"Duplicate orchestrator tool handler for {tool_name!r}: "
                    f"registered in both {owners[tool_name]!r} and {domain!r}"
                )
            merged[tool_name] = handler
            owners[tool_name] = domain
    return merged


from . import asset_tools, browser_tools, captcha_identity_tools, mail_tools, workspace_tools  # noqa: E402

DOMAIN_REGISTRIES: dict[str, dict[str, ToolHandler]] = {
    "browser": browser_tools.HANDLERS,
    "mail": mail_tools.HANDLERS,
    "asset": asset_tools.HANDLERS,
    "workspace": workspace_tools.HANDLERS,
    "captcha_identity": captcha_identity_tools.HANDLERS,
}

TOOL_HANDLERS: dict[str, ToolHandler] = build_tool_registry(DOMAIN_REGISTRIES)

_missing_pre = PRE_RESOLUTION_TOOL_NAMES - set(TOOL_HANDLERS)
if _missing_pre:
    raise RuntimeError(f"Missing pre-resolution tool handlers: {sorted(_missing_pre)}")


def get_tool_handler(name: str) -> ToolHandler | None:
    """Return the registered handler for a workbench tool name, or None."""
    return TOOL_HANDLERS.get(name)


__all__ = [
    "DOMAIN_REGISTRIES",
    "PRE_RESOLUTION_TOOL_NAMES",
    "TOOL_HANDLERS",
    "ToolExecContext",
    "ToolHandler",
    "asset_tools",
    "browser_tools",
    "build_tool_registry",
    "captcha_identity_tools",
    "get_tool_handler",
    "mail_tools",
    "workspace_tools",
]

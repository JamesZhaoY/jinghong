"""Unit tests for the modular host.orchestrator_tools dispatch architecture."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from host.agent_orchestrator import (
    ActiveRunState,
    AgentOrchestrator,
    _is_allowed_subagent_write_path,
    _operator_requested_write,
    _should_route_protocol_direct,
    _subagent_evidence_id_visible,
    _successful_tool_call_ids,
    get_workbench_tools_schema,
    make_browser_session_key,
)
from host.orchestrator_tools import (
    DOMAIN_REGISTRIES,
    PRE_RESOLUTION_TOOL_NAMES,
    TOOL_HANDLERS,
    build_tool_registry,
    get_tool_handler,
)


def _make_orchestrator(tmp_path: Path) -> AgentOrchestrator:
    class _Store:
        def __init__(self) -> None:
            self.data_dir = tmp_path / "data"
            self.data_dir.mkdir(parents=True, exist_ok=True)

        def get_settings(self) -> dict[str, Any]:
            return {}

        def save_agent_run(self, *_a: Any, **_k: Any) -> None:
            pass

        def list_vault_entries(self, *, site: str = "", query: str = "") -> list[dict[str, Any]]:
            return [
                {
                    "id": "cred_001",
                    "site": site or "example.com",
                    "kind": "account",
                    "label": "demo-login",
                    "account": "alice@example.com",
                    "status": "active",
                }
            ]

        def list_documents(self, *, site: str = "", query: str = "") -> list[dict[str, Any]]:
            return [
                {
                    "id": "doc_001",
                    "site": site or "example.com",
                    "title": "API Notes",
                    "summary": "Summary text",
                    "tags": ["api"],
                    "version": 2,
                }
            ]

        def list_source_scripts(
            self, *, site: str = "", query: str = "", language: str = ""
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": "src_001",
                    "site": site or "example.com",
                    "title": "Login Script",
                    "filename": "login.py",
                    "language": language or "python",
                    "description": "Demo script",
                    "tags": ["auth"],
                    "params_count": 1,
                    "last_run_status": "ok",
                }
            ]

    docker_mgr = MagicMock()
    docker_mgr.sandbox_rpc = AsyncMock(return_value={"ok": True})
    docker_mgr.allocate_working_slot = AsyncMock(
        return_value={"ok": True, "slot": {"slot_id": 1, "proxy_url": "http://127.0.0.1:9001"}}
    )
    docker_mgr.gateway_request = AsyncMock(return_value={"ok": True})

    mail_gw = MagicMock()
    mail_gw.list_cached_accounts = MagicMock(
        return_value={
            "total": 1,
            "counts": {"total": 1},
            "mail_tags": [{"id": "tag_1", "name": "vip", "color": "blue", "is_system": False, "account_count": 1}],
            "accounts": [
                {
                    "email": "box@example.test",
                    "source": "cf",
                    "kind": "temp",
                    "label": "demo",
                    "status": "ok",
                    "has_token": 1,
                    "tags": [],
                    "usage_summary": {},
                }
            ],
        }
    )
    mail_gw.wait_for_verification = AsyncMock(return_value={"ok": True, "code": "123456"})

    return AgentOrchestrator(
        store=_Store(),  # type: ignore[arg-type]
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )


def _make_run(run_id: str = "run_dispatch01", **kwargs: Any) -> ActiveRunState:
    return ActiveRunState(run_id=run_id, title="dispatch test", provider_id="p1", turn_seq=1, **kwargs)


def test_registry_has_no_duplicates_and_matches_schema_100_percent() -> None:
    schema_names = [
        item.get("name") or (item.get("function") or {}).get("name")
        for item in get_workbench_tools_schema()
    ]
    assert len(schema_names) == len(set(schema_names)), "Schema itself must not contain duplicate tool names"

    domain_total = sum(len(handlers) for handlers in DOMAIN_REGISTRIES.values())
    assert domain_total == len(TOOL_HANDLERS), "Domain registries must have zero overlapping tool names"
    assert set(TOOL_HANDLERS.keys()) == set(schema_names)
    assert PRE_RESOLUTION_TOOL_NAMES.issubset(set(TOOL_HANDLERS.keys()))
    assert len(PRE_RESOLUTION_TOOL_NAMES) == 5

    for tool_name, handler in TOOL_HANDLERS.items():
        assert inspect.iscoroutinefunction(handler), f"Handler for {tool_name} must be async"
        assert get_tool_handler(tool_name) is handler

    assert get_tool_handler("definitely_not_a_real_tool") is None


def test_build_tool_registry_rejects_duplicate_tool_names() -> None:
    async def _h1(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"ok": True}

    async def _h2(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"ok": True}

    with pytest.raises(RuntimeError, match="Duplicate orchestrator tool handler"):
        build_tool_registry({"dom_a": {"dup_tool": _h1}, "dom_b": {"dup_tool": _h2}})


def test_domain_registries_cover_expected_core_tools() -> None:
    expected_by_domain = {
        "browser": {
            "proxy_allocate_slot",
            "protocol_http_request",
            "browser_open_session",
            "browser_close_session",
            "browser_goto",
            "browser_snapshot",
            "browser_click",
            "browser_type",
            "browser_act_batch",
            "browser_wait_for_human",
        },
        "mail": {
            "mail_list_accounts",
            "mail_list_site_usages",
            "mail_lease_address",
            "mail_report_usage",
            "mail_read_messages",
            "mail_wait_verification",
        },
        "asset": {
            "vault_propose_credential",
            "document_propose_archive",
            "source_propose_code",
            "source_search",
            "source_reference",
            "vault_search",
            "document_search",
            "document_reference",
            "vault_reference",
            "vault_totp_code",
            "vault_card_cvv",
        },
        "workspace": {
            "rea_analyze_js_bundle",
            "rea_inspect_har_capture",
            "rea_inspect_evidence_view",
            "rea_call_any_tool",
            "rea_build_agent_env",
            "sandbox_fs",
            "sandbox_run_python",
            "workflow_run_batch",
            "result_read",
            "subagent_spawn",
            "subagent_wait",
            "subagent_list",
            "subagent_send",
            "subagent_stop",
        },
        "captcha_identity": {
            "vision_solve_captcha",
            "captcha_driver",
            "judge_captcha",
            "captcha_solve_external",
            "password_generate",
            "identity_generate",
            "task_plan",
            "task_checkpoint",
            "task_validate",
        },
    }
    for domain, required_tools in expected_by_domain.items():
        assert domain in DOMAIN_REGISTRIES
        missing = required_tools - set(DOMAIN_REGISTRIES[domain].keys())
        assert not missing, f"Domain {domain!r} missing expected tools: {sorted(missing)}"


@pytest.mark.asyncio
async def test_unknown_tool_and_policy_guard(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)
    run = _make_run()

    with pytest.raises(ValueError, match="Unknown workbench tool: bogus_tool_xyz"):
        await orch._execute_tool(run, "bogus_tool_xyz", {})

    classified = orch._classify_tool_error("bogus_tool_xyz", ValueError("Unknown workbench tool: bogus_tool_xyz"))
    assert isinstance(classified, dict)
    assert "bogus_tool_xyz" in str(classified.get("error") or "")

    ro_run = _make_run(run_id="run_ro", policy="readonly", permissions=["documents"])
    denied = await orch._execute_tool(ro_run, "browser_goto", {"url": "https://example.com"})
    assert denied["ok"] is False
    assert denied["error_kind"] == "policy_denied"
    assert denied["retryable"] is False
    orch.docker_mgr.sandbox_rpc.assert_not_awaited()

    denied_unknown = await orch._execute_tool(ro_run, "bogus_tool_xyz", {})
    assert denied_unknown["ok"] is False
    assert denied_unknown["error_kind"] == "policy_denied"


@pytest.mark.asyncio
async def test_end_to_end_dispatch_across_all_domains(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)
    run = _make_run()
    orch.active_runs[run.run_id] = run

    # 1. Browser / proxy domain
    slot_res = await orch._execute_tool(run, "proxy_allocate_slot", {"region": "US"})
    assert slot_res["ok"] is True
    assert slot_res["browser_id"] == "default"
    assert slot_res["session_id"] == make_browser_session_key(run.run_id, "default")
    assert run.active_slot["slot_id"] == 1

    orch.docker_mgr.sandbox_rpc = AsyncMock(return_value={"ok": True, "url": "https://example.test", "elements": []})
    orch._schedule_browser_preview = AsyncMock()  # type: ignore[method-assign]
    snap_res = await orch._execute_tool(run, "browser_snapshot", {"browser_id": "tabA"})
    assert snap_res["ok"] is True
    orch.docker_mgr.sandbox_rpc.assert_awaited_once_with(
        "GET",
        "browser/snapshot",
        params={"session_id": make_browser_session_key(run.run_id, "tabA")},
    )

    # 2. Mail domain
    mail_res = await orch._execute_tool(run, "mail_list_accounts", {"limit": 10})
    assert mail_res["ok"] is True
    assert mail_res["total"] == 1
    assert mail_res["accounts"][0]["email"] == "box@example.test"

    verify_res = await orch._execute_tool(run, "mail_wait_verification", {"email": "box@example.test", "timeout_sec": 5})
    assert verify_res == {"ok": True, "code": "123456"}

    # 3. Asset domain (vault / document / source)
    vault_res = await orch._execute_tool(run, "vault_search", {"site": "example.com"})
    assert vault_res["ok"] is True
    assert vault_res["count"] == 1
    assert vault_res["entries"][0]["id"] == "cred_001"
    assert vault_res["entries"][0]["account"] != "alice@example.com"

    doc_res = await orch._execute_tool(run, "document_search", {"site": "example.com"})
    assert doc_res["ok"] is True
    assert doc_res["documents"][0]["id"] == "doc_001"

    src_res = await orch._execute_tool(run, "source_search", {"site": "example.com"})
    assert src_res["count"] == 1
    assert src_res["sources"][0]["id"] == "src_001"

    # 4. Workspace domain (sandbox_fs, rea, subagent)
    orch.docker_mgr.sandbox_rpc = AsyncMock(return_value={"ok": True, "entries": ["a.py"]})
    fs_res = await orch._execute_tool(run, "sandbox_fs", {"action": "list", "path": "tmp"})
    assert fs_res == {"ok": True, "entries": ["a.py"]}

    orch.docker_mgr.sandbox_rpc = AsyncMock(return_value={"ok": True, "view": "summary"})
    rea_res = await orch._execute_tool(
        run, "rea_call_any_tool", {"tool_name": "inspect_bundle", "arguments": {"path": "/sandbox/a.js"}}
    )
    assert rea_res == {"ok": True, "view": "summary"}

    orch._tool_subagent_list = AsyncMock(return_value={"ok": True, "subagents": []})  # type: ignore[method-assign]
    sub_res = await orch._execute_tool(run, "subagent_list", {})
    assert sub_res == {"ok": True, "subagents": []}

    # 5. Captcha / Identity / Task planning domain
    orch._captcha_solve_external = AsyncMock(return_value={"ok": True, "token": "tok_123"})  # type: ignore[method-assign]
    cap_res = await orch._execute_tool(run, "captcha_solve_external", {"site_key": "k"})
    assert cap_res == {"ok": True, "token": "tok_123"}

    pw_res = await orch._execute_tool(run, "password_generate", {"length": 16, "count": 1})
    assert "password" in pw_res or "passwords" in pw_res

    id_res = await orch._execute_tool(run, "identity_generate", {"country_code": "US", "count": 1})
    assert "error" not in id_res

    val_res = await orch._execute_tool(
        run,
        "task_validate",
        {"goal": "verify dispatch", "checks": [{"name": "step1", "passed": True, "evidence": "ok"}]},
    )
    assert run.validation_attempted is True
    assert isinstance(val_res, dict)


def test_agent_orchestrator_backward_compatible_reexports() -> None:
    assert callable(_should_route_protocol_direct)
    assert callable(_is_allowed_subagent_write_path)
    assert callable(_subagent_evidence_id_visible)
    assert callable(_successful_tool_call_ids)
    assert callable(_operator_requested_write)

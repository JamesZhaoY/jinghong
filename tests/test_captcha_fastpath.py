"""Fast-path routing tests for `_captcha_driver`.

The point of the policy is to spend a vision call only when the challenge actually needs
one. These tests drive `_captcha_driver` with fake collaborators and assert on how many
times the vision model was consulted.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator


class _Store:
    def __init__(self, data_dir: Path, vision: dict[str, Any] | None = None) -> None:
        self.data_dir = data_dir
        self._vision = vision

    def get_provider(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {"id": "p1", "model": "test-model", "protocol": "openai_chat"}

    def get_vision_provider(self, **_k: Any) -> dict[str, Any] | None:
        return self._vision

    def get_settings(self) -> dict[str, Any]:
        return {}


class _Docker:
    """Returns a scripted probe state, then a successful apply, then a cleared probe."""

    def __init__(self, page_url: str, kind: str, tiles: list[dict[str, Any]] | None = None) -> None:
        self.page_url = page_url
        self.kind = kind
        self.tiles = tiles or []
        self.calls: list[dict[str, Any]] = []

    async def sandbox_rpc(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json_body") or {}
        self.calls.append({"path": path, "body": body})
        action = body.get("action")
        if action == "probe":
            # First probe sees the challenge; after an apply it is gone.
            applied_before = any(c["body"].get("action") == "apply" for c in self.calls[:-1])
            if applied_before:
                return {"ok": True, "url": self.page_url, "kind": "none", "tiles": []}
            return {
                "ok": True,
                "url": self.page_url,
                "kind": self.kind,
                "instruction": "Select all traffic lights",
                "tiles": self.tiles,
                "shot": {"image_b64": "Zm9v", "width": 300, "height": 300, "image_mime": "image/jpeg"},
            }
        if action == "apply":
            return {"ok": True, "executed": len(body.get("commands") or []), "state": {"kind": "none"}}
        return {"ok": True}


def _make_orch(tmp_path: Path, *, vision: dict[str, Any] | None) -> AgentOrchestrator:
    return AgentOrchestrator(
        store=_Store(tmp_path / "data", vision),  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )


GRID_TILES = [
    {"index": 0, "row": 0, "col": 0},
    {"index": 1, "row": 0, "col": 1},
    {"index": 2, "row": 0, "col": 2},
    {"index": 3, "row": 1, "col": 0},
]


def test_first_sight_of_turnstile_takes_direct_path(tmp_path: Path) -> None:
    """A bare Turnstile widget is solved by one click — no vision, even with no history."""
    docker = _Docker("https://shop.example/login", "turnstile")
    orch = _make_orch(tmp_path, vision={"name": "vis"})
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch.llm_gw.vision_complete = AsyncMock(side_effect=AssertionError("vision must not be called"))
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    assert result["ok"] is True
    assert orch.llm_gw.vision_complete.await_count == 0
    assert result["routing"]["path"] == "direct"
    assert result["routing"]["source"] == "probe"


def test_remembered_direct_site_skips_vision_without_provider(tmp_path: Path) -> None:
    """With no vision provider configured, a `direct` challenge must still succeed."""
    docker = _Docker("https://shop.example/login", "recaptcha_anchor")
    orch = _make_orch(tmp_path, vision=None)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch.captcha_policy.record_success("https://shop.example/login", kind="recaptcha_anchor")
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    assert result["ok"] is True
    assert result["routing"]["path"] == "direct"
    assert result["routing"]["source"] == "probe"


def test_grid_requires_vision_and_uses_it(tmp_path: Path) -> None:
    """An interactive grid still goes through the vision model."""
    docker = _Docker("https://shop.example/register", "recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision={"name": "vis"})
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._vision_pick_tiles = AsyncMock(return_value={"ok": True, "tiles": [1, 3], "raw": "TILES: 1,3"})  # type: ignore[method-assign]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    assert result["ok"] is True
    assert orch._vision_pick_tiles.await_count == 1
    assert result["routing"]["path"] == "grid"


def test_grid_without_vision_provider_fails_cleanly(tmp_path: Path) -> None:
    docker = _Docker("https://shop.example/register", "recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision=None)
    orch.docker_mgr = docker  # type: ignore[assignment]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    assert result["ok"] is False
    assert result["reason"] == "no_vision_provider"
    assert result["routing"]["path"] == "grid"


def test_policy_failure_degrades_to_unknown(tmp_path: Path) -> None:
    """A broken policy must not take the challenge flow down with it."""
    docker = _Docker("https://shop.example/login", "turnstile")
    orch = _make_orch(tmp_path, vision={"name": "vis"})
    orch.docker_mgr = docker  # type: ignore[assignment]

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("policy exploded")

    orch.captcha_policy.decide = _boom  # type: ignore[method-assign]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    assert result["ok"] is True
    assert result["routing"]["path"] == "unknown"
    assert result["routing"]["source"] == "default"


def test_success_is_remembered_for_next_visit(tmp_path: Path) -> None:
    docker = _Docker("https://shop.example/login", "hcaptcha")
    orch = _make_orch(tmp_path, vision={"name": "vis"})
    orch.docker_mgr = docker  # type: ignore[assignment]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 2}))

    decision = orch.captcha_policy.decide("https://shop.example/login")
    assert decision.path == "direct"
    assert decision.source == "history"


def test_probe_and_apply_actions_are_untouched(tmp_path: Path) -> None:
    """Only `solve` consults the policy; probe/apply keep their old shape."""
    docker = _Docker("https://shop.example/login", "turnstile")
    orch = _make_orch(tmp_path, vision=None)
    orch.docker_mgr = docker  # type: ignore[assignment]

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("policy should not run")

    orch.captcha_policy.decide = _boom  # type: ignore[method-assign]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    probed = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "probe"}))
    assert probed["ok"] is True
    assert probed["grid"] == "300x300 px"
    assert "routing" not in probed

    applied = asyncio.run(
        orch._captcha_driver(run, "run_test1", {"action": "apply", "commands": [{"action": "click_anchor"}]})
    )
    assert applied["ok"] is True
    assert "routing" not in applied


def test_unstructured_challenge_reports_routing(tmp_path: Path) -> None:
    docker = _Docker("https://shop.example/login", "slider", [])
    orch = _make_orch(tmp_path, vision={"name": "vis"})
    orch.docker_mgr = docker  # type: ignore[assignment]
    run = ActiveRunState(run_id="run_test1", title="t", provider_id="p1")

    result = asyncio.run(orch._captcha_driver(run, "run_test1", {"action": "solve", "max_rounds": 1}))

    assert result["ok"] is False
    assert result["reason"] == "unstructured_challenge"
    assert result["routing"]["path"] == "text"

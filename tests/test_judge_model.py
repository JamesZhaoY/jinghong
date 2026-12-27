"""Judge model (TypeSafe System One / Jev) integration tests for the CAPTCHA workflow."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.judge_client import (
    JudgeError,
    build_systemone_request,
    normalize_answer,
    normalize_judge_base,
    parse_systemone_response,
    systemone_complete,
)
from host.llm_gateway import NormalizedLLMResponse
from host.state_db import HostStateStore


class _Store:
    def __init__(
        self,
        data_dir: Path,
        vision: dict[str, Any] | None = None,
        judge: dict[str, Any] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self._vision = vision
        self._judge = judge

    def get_provider(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {"id": "p1", "model": "test-model", "protocol": "openai_chat"}

    def get_vision_provider(self, **_k: Any) -> dict[str, Any] | None:
        return self._vision

    def get_judge_provider(self, **_k: Any) -> dict[str, Any] | None:
        return self._judge

    def get_settings(self) -> dict[str, Any]:
        return {}


class _Docker:
    def __init__(self, kind: str, tiles: list[dict[str, Any]] | None = None) -> None:
        self.kind = kind
        self.tiles = tiles or []
        self.calls: list[dict[str, Any]] = []

    async def sandbox_rpc(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json_body") or {}
        self.calls.append({"method": method, "path": path, "body": body, "params": kwargs.get("params")})
        action = body.get("action")
        if path == "browser/screenshot":
            return {
                "image_b64": "Zm9v",
                "image_mime": "image/jpeg",
                "url": "https://shop.example/login",
                "title": "Login",
            }
        if action == "probe":
            applied_before = any(c["body"].get("action") == "apply" for c in self.calls[:-1])
            if applied_before:
                return {"ok": True, "url": "https://shop.example/login", "kind": "none", "tiles": []}
            return {
                "ok": True,
                "url": "https://shop.example/login",
                "kind": self.kind,
                "instruction": "Select all traffic lights",
                "tiles": self.tiles,
                "shot": {"image_b64": "Zm9v", "width": 300, "height": 300, "image_mime": "image/jpeg"},
            }
        if action == "apply":
            return {"ok": True, "executed": len(body.get("commands") or []), "state": {"kind": "none"}}
        return {"ok": True}


GRID_TILES = [
    {"index": 0, "row": 0, "col": 0},
    {"index": 1, "row": 0, "col": 1},
    {"index": 2, "row": 0, "col": 2},
    {"index": 3, "row": 1, "col": 0},
]

JUDGE_PROVIDER = {
    "id": "judge1",
    "name": "jev",
    "protocol": "typesafe_systemone",
    "base_url": "https://api.typesafe.ai",
    "model": "jev-latest",
    "api_key": "k",
}


def _make_orch(
    tmp_path: Path,
    *,
    vision: dict[str, Any] | None = None,
    judge: dict[str, Any] | None = None,
) -> AgentOrchestrator:
    return AgentOrchestrator(
        store=_Store(tmp_path / "data", vision, judge),  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )


def test_normalize_judge_base_strips_endpoint_suffixes() -> None:
    assert normalize_judge_base("https://api.typesafe.ai/v1/systemone") == "https://api.typesafe.ai"
    assert normalize_judge_base("https://api.typesafe.ai/v1/models/") == "https://api.typesafe.ai"
    assert normalize_judge_base("https://api.typesafe.ai/v1") == "https://api.typesafe.ai"
    assert normalize_judge_base("https://api.typesafe.ai/") == "https://api.typesafe.ai"
    with pytest.raises(JudgeError):
        normalize_judge_base("ftp://api.typesafe.ai")
    with pytest.raises(JudgeError):
        normalize_judge_base("https://user:pw@api.typesafe.ai")


def test_build_systemone_request_text_only() -> None:
    body, files = build_systemone_request(
        model="jev-latest",
        state="challenge state",
        questions={"q": {"type": "noul", "instructions": "is it solved?"}},
    )
    assert files is None
    assert body == {
        "model": "jev-latest",
        "state": "challenge state",
        "questions": {"q": {"type": "noul", "instructions": "is it solved?"}},
    }
    assert "assets" not in body


def test_build_systemone_request_with_image_uses_asset_placeholder() -> None:
    raw = b"\xff\xd8\xff-fake-jpeg"
    body, files = build_systemone_request(
        model="jev-latest",
        state="grid state",
        questions={"tile_0": {"type": "noul", "instructions": "matches?"}},
        image_b64=base64.b64encode(raw).decode(),
        image_mime="image/jpeg",
    )
    assert files is not None
    assert "asset-0" in files
    name, data, mime = files["asset-0"]
    assert name == "asset-0"
    assert data == raw
    assert mime == "image/jpeg"
    refs = list((body.get("assets") or {}).keys())
    assert len(refs) == 1
    assert refs[0].startswith("<image:") and refs[0].endswith(">")
    assert body["state"].startswith(refs[0])
    assert body["assets"][refs[0]] == {"type": "image", "part": "asset-0"}


def test_normalize_answer_shapes() -> None:
    noul = normalize_answer({"type": "noul", "noul": 0.92})
    assert noul["value"] is True
    assert noul["probability"] == pytest.approx(0.92)
    assert noul["confidence"] == pytest.approx(0.84)

    choice = normalize_answer(
        {"type": "choice", "choice": "vision", "confidence": 0.8, "probabilities": {"vision": 0.8, "direct": 0.2}}
    )
    assert choice["choice"] == "vision"
    assert choice["probabilities"]["direct"] == pytest.approx(0.2)

    box = normalize_answer({"type": "box", "box": {"top": 0.1, "bottom": 0.5, "left": 0.2, "right": 0.6}, "confidence": 0.7})
    assert box["box"]["top"] == pytest.approx(0.1)
    assert box["confidence"] == pytest.approx(0.7)


def test_parse_systemone_response_rejects_missing_answers() -> None:
    with pytest.raises(JudgeError):
        parse_systemone_response({"model": "jev-latest"})


def test_systemone_complete_sends_bearer_and_parses_choice() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["content_type"] = request.headers.get("content-type", "")
        return httpx.Response(
            200,
            json={
                "model": "jev-latest",
                "answers": {
                    "next_action": {
                        "type": "choice",
                        "choice": "vision",
                        "confidence": 0.9,
                        "probabilities": {"vision": 0.9, "direct": 0.1},
                    }
                },
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = asyncio.run(
            systemone_complete(
                {**JUDGE_PROVIDER, "base_url": "https://api.typesafe.ai/v1"},
                state="state",
                questions={"next_action": {"type": "choice", "criteria": {"vision": "v", "direct": "d"}}},
                client=client,
            )
        )
    finally:
        asyncio.run(client.aclose())
    assert captured["url"] == "https://api.typesafe.ai/v1/systemone"
    assert captured["auth"] == "Bearer k"
    assert "application/json" in captured["content_type"]
    assert res["ok"] is True
    assert res["model"] == "jev-latest"
    assert res["answers"]["next_action"]["choice"] == "vision"
    assert res["answers"]["next_action"]["confidence"] == pytest.approx(0.9)


def test_systemone_complete_multipart_when_image_present() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={"model": "jev-latest", "answers": {"tile_0": {"type": "noul", "noul": 0.8}}, "usage": {}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = asyncio.run(
            systemone_complete(
                JUDGE_PROVIDER,
                state="state",
                questions={"tile_0": {"type": "noul", "instructions": "matches?"}},
                image_b64=base64.b64encode(b"\xff\xd8\xff-fake").decode(),
                client=client,
            )
        )
    finally:
        asyncio.run(client.aclose())
    assert captured["content_type"].startswith("multipart/form-data")
    assert b'name="request"' in captured["body"]
    assert b'name="asset-0"' in captured["body"]
    assert b"<image:" in captured["body"]
    assert res["answers"]["tile_0"]["value"] is True


def test_systemone_http_error_raises_judge_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad key"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(JudgeError) as excinfo:
            asyncio.run(
                systemone_complete(
                    JUDGE_PROVIDER,
                    state="state",
                    questions={"q": {"type": "noul", "instructions": "x"}},
                    client=client,
                )
            )
    finally:
        asyncio.run(client.aclose())
    assert excinfo.value.code == "http_error"


def test_judge_provider_role_persists_and_is_single_select(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    first = store.upsert_provider(
        name="jev",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.ai",
        model="jev-latest",
        api_key="k1",
        is_judge=True,
    )
    second = store.upsert_provider(
        name="judge2",
        protocol="openai_chat",
        base_url="https://example.test",
        model="m",
        api_key="k2",
        is_judge=True,
    )
    assert store.get_provider(first["id"])["is_judge"] is False
    active = store.get_judge_provider(include_secret=True)
    assert active is not None and active["id"] == second["id"]
    assert active["api_key"] == "k2"
    listed = {row["id"]: row for row in store.list_providers()}
    assert listed[second["id"]]["is_judge"] is True
    assert listed[first["id"]]["is_judge"] is False


def test_generic_judge_provider_uses_gateway_json_contract(tmp_path: Path) -> None:
    orch = _make_orch(tmp_path)
    orch.llm_gw.complete = AsyncMock(
        return_value=NormalizedLLMResponse(
            content='{"answers": {"next_action": {"choice": "direct", "confidence": 0.9}}}',
            raw_model="generic-judge",
        )
    )
    run = ActiveRunState(run_id="r1", title="t", provider_id="p1")
    provider = {"name": "g", "protocol": "openai_chat", "model": "m", "api_key": "k"}
    res = asyncio.run(
        orch._judge_ask(
            run,
            provider,
            state_text="challenge_kind: turnstile",
            questions={"next_action": {"type": "choice", "criteria": {"direct": "d", "vision": "v"}}},
        )
    )
    assert res["ok"] is True
    assert res["source"] == "generic"
    assert res["answers"]["next_action"]["choice"] == "direct"
    assert res["answers"]["next_action"]["confidence"] == pytest.approx(0.9)


def test_driver_escalates_to_human_when_judge_decides_human(tmp_path: Path) -> None:
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch.llm_gw.vision_complete = AsyncMock(side_effect=AssertionError("vision must not be called"))
    orch._judge_ask = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {"next_action": {"type": "choice", "choice": "human", "confidence": 0.9, "probabilities": {}}},
        }
    )
    run = ActiveRunState(run_id="r_human", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert result["ok"] is False
    assert result["reason"] == "judge_escalate_human"
    assert result["judge"]["action"] == "human"
    assert not any(c["body"].get("action") == "apply" for c in docker.calls)


def test_driver_uses_judge_tile_verdict_without_vision(tmp_path: Path) -> None:
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision={"name": "vis", "protocol": "openai_chat", "model": "v"}, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._vision_pick_tiles = AsyncMock(side_effect=AssertionError("vision must not be called"))  # type: ignore[method-assign]

    async def fake_judge(run: Any, provider: Any, *, state_text: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if "next_action" in questions:
            return {
                "ok": True,
                "model": "jev-latest",
                "source": "systemone",
                "provider": "jev",
                "answers": {"next_action": {"type": "choice", "choice": "vision", "confidence": 0.95, "probabilities": {}}},
            }
        answers = {}
        for name in questions:
            idx = int(name.split("_")[1])
            prob = 0.9 if idx in (1, 3) else 0.1
            answers[name] = {"type": "noul", "probability": prob, "value": prob >= 0.5, "confidence": abs(prob - 0.5) * 2}
        return {"ok": True, "model": "jev-latest", "source": "systemone", "provider": "jev", "answers": answers}

    orch._judge_ask = fake_judge  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_grid", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert result["ok"] is True
    apply_calls = [c for c in docker.calls if c["body"].get("action") == "apply"]
    assert apply_calls, "expected an apply call"
    clicked = [c["index"] for c in apply_calls[0]["body"]["commands"] if c.get("action") == "click_tile"]
    assert clicked == [1, 3]
    assert result["rounds"][0]["picked_by"] == "judge"


def test_driver_falls_back_to_vision_when_judge_fails(tmp_path: Path) -> None:
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision={"name": "vis", "protocol": "openai_chat", "model": "v"}, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._judge_ask = AsyncMock(  # type: ignore[method-assign]
        return_value={"ok": False, "reason": "judge_call_failed", "message": "boom"}
    )
    orch._vision_pick_tiles = AsyncMock(return_value={"ok": True, "tiles": [0], "raw": "TILES: 0"})  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_fallback", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert result["ok"] is True
    assert orch._vision_pick_tiles.await_count == 1
    apply_calls = [c for c in docker.calls if c["body"].get("action") == "apply"]
    clicked = [c["index"] for c in apply_calls[0]["body"]["commands"] if c.get("action") == "click_tile"]
    assert clicked == [0]
    assert result["rounds"][0]["picked_by"] == "vision"


def test_driver_confirms_low_confidence_judge_with_vision(tmp_path: Path) -> None:
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision={"name": "vis", "protocol": "openai_chat", "model": "v"}, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]

    async def uncertain_judge(run: Any, provider: Any, *, state_text: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if "next_action" in questions:
            return {
                "ok": True,
                "model": "jev-latest",
                "source": "systemone",
                "provider": "jev",
                "answers": {"next_action": {"type": "choice", "choice": "vision", "confidence": 0.9, "probabilities": {}}},
            }
        return {
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {name: {"type": "noul", "probability": 0.5, "value": True, "confidence": 0.0} for name in questions},
        }

    orch._judge_ask = uncertain_judge  # type: ignore[method-assign]
    orch._vision_pick_tiles = AsyncMock(return_value={"ok": True, "tiles": [2], "raw": "TILES: 2"})  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_confirm", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert result["ok"] is True
    assert orch._vision_pick_tiles.await_count == 1
    apply_calls = [c for c in docker.calls if c["body"].get("action") == "apply"]
    clicked = [c["index"] for c in apply_calls[0]["body"]["commands"] if c.get("action") == "click_tile"]
    assert clicked == [2]
    assert result["rounds"][0]["picked_by"] == "vision"


def test_judge_captcha_tool_requires_provider(tmp_path: Path) -> None:
    orch = _make_orch(tmp_path)
    run = ActiveRunState(run_id="r_tool", title="t", provider_id="p1")
    res = asyncio.run(orch._judge_captcha(run, "s", {"question": "Is the challenge still visible?"}))
    assert res["ok"] is False
    assert res["reason"] == "no_judge_provider"


def test_judge_captcha_tool_returns_typed_answer(tmp_path: Path) -> None:
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._judge_ask = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {"answer": {"type": "noul", "probability": 0.87, "value": True, "confidence": 0.74}},
        }
    )
    run = ActiveRunState(run_id="r_tool2", title="t", provider_id="p1")
    res = asyncio.run(
        orch._judge_captcha(run, "s", {"question": "Is a challenge still visible?", "kind": "yes_no"})
    )
    assert res["ok"] is True
    assert res["answer"]["value"] is True
    assert res["answer"]["probability"] == pytest.approx(0.87)
    assert res["model"] == "jev-latest"


def test_gateway_test_provider_uses_systemone_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    from host.llm_gateway import UnifiedLLMGateway

    async def fake_complete(provider: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "model": "jev-latest",
            "answers": {"probe": {"type": "noul", "probability": 0.99, "value": True, "confidence": 0.98}},
            "usage": {},
        }

    monkeypatch.setattr("host.judge_client.systemone_complete", fake_complete)
    gateway = UnifiedLLMGateway()
    res = asyncio.run(
        gateway.test_provider(
            {
                "protocol": "typesafe_systemone",
                "base_url": "https://api.typesafe.ai",
                "model": "jev-latest",
                "api_key": "k",
            }
        )
    )
    assert res["ok"] is True
    assert res["protocol"] == "typesafe_systemone"
    assert res["model"] == "jev-latest"


# =========================================================================
# Regression tests for code-review findings (P0-1 .. P2-2)
# =========================================================================


def test_judge_outbound_redacts_vault_secrets_in_questions_and_criteria(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-1: Vault secrets in judge_captcha question/options and tile instructions must never leak outbound."""
    from host.llm_gateway import UnifiedLLMGateway
    from host.watchdog import SystemWatchdog

    secret = "sk-vault-super-secret-99887766"
    store = HostStateStore(data_dir=tmp_path)
    store.create_vault_entry(site="example.test", label="api", account="acct", secret=secret, kind="api_key")
    store.upsert_provider(
        name="jev",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.dev",
        model="jev-latest",
        api_key="ts-key-single-123456",
        is_judge=True,
    )
    watchdog = SystemWatchdog(store=store)
    gw = UnifiedLLMGateway(watchdog=watchdog)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=_Docker("recaptcha_grid", GRID_TILES),  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=gw,
        event_broadcaster=lambda *_a, **_k: None,
        watchdog=watchdog,
    )
    captured: list[dict[str, Any]] = []

    async def fake_sysone(provider: Any, *, state: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        captured.append({"state": state, "questions": questions})
        first_opt = next(iter((questions.get("answer") or {}).get("criteria", {"abort": "abort"}).keys()))
        return {
            "ok": True,
            "model": "jev-latest",
            "answers": {"answer": {"type": "choice", "choice": first_opt, "confidence": 0.9}},
            "usage": {"input_tokens": 120, "output_tokens": 30},
        }

    monkeypatch.setattr("host.judge_client.systemone_complete", fake_sysone)
    run = ActiveRunState(run_id="r_redact", title="t", provider_id="p1")
    res = asyncio.run(
        orch._judge_captcha(
            run,
            "s",
            {
                "kind": "choice",
                "question": f"Should we submit {secret}?",
                "options": [f"use {secret}", "abort"],
                "include_screenshot": False,
            },
        )
    )
    assert res["ok"] is True
    assert captured
    wire = json.dumps(captured[0], ensure_ascii=False)
    assert secret not in wire
    # P1-5: System One usage is folded into run.usage_totals without clobbering main model metrics.
    assert run.usage_totals["prompt_tokens"] >= 120
    assert run.usage_totals["completion_tokens"] >= 30
    assert run.usage_totals["calls"] >= 1


def test_systemone_transport_errors_scrub_api_keys_and_proxy_credentials() -> None:
    """P0-1: Transport errors must scrub both API keys and proxy URL passwords."""

    def boom_key(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with header {request.headers.get('authorization')}")

    client1 = httpx.AsyncClient(transport=httpx.MockTransport(boom_key))
    try:
        with pytest.raises(JudgeError) as exc1:
            asyncio.run(
                systemone_complete(
                    {**JUDGE_PROVIDER, "api_key": "ts-secret-key-AAA111"},
                    state="s",
                    questions={"q": {"type": "noul"}},
                    client=client1,
                )
            )
    finally:
        asyncio.run(client1.aclose())
    assert "ts-secret-key-AAA111" not in str(exc1.value)

    def boom_proxy(request: httpx.Request) -> httpx.Response:
        raise httpx.ProxyError("407 Proxy Authentication Required for http://proxyuser:SuperSecretPass99@10.0.0.1:8080")

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(boom_proxy))
    try:
        with pytest.raises(JudgeError) as exc2:
            asyncio.run(
                systemone_complete(
                    {**JUDGE_PROVIDER, "proxy_url": "http://proxyuser:SuperSecretPass99@10.0.0.1:8080"},
                    state="s",
                    questions={"q": {"type": "noul"}},
                    client=client2,
                )
            )
    finally:
        asyncio.run(client2.aclose())
    assert "SuperSecretPass99" not in str(exc2.value)


def test_generic_judge_never_inverts_false_confidence_into_tile_pick(tmp_path: Path) -> None:
    """P0-2: Generic judge returning value=false with low confidence must never invert to prob >= 0.5."""
    orch = _make_orch(tmp_path)
    orch.llm_gw.vision_complete = AsyncMock(
        return_value=NormalizedLLMResponse(
            content=json.dumps(
                {
                    "answers": {
                        "tile_0": {"value": False, "confidence": 0.4},
                        "tile_1": {"value": False, "confidence": 0.0},
                        "tile_2": {"value": True, "confidence": 0.9},
                        "tile_3": {"value": False, "confidence": 0.8},
                    }
                }
            ),
            raw_model="gpt-4o",
        )
    )
    run = ActiveRunState(run_id="r_p02", title="t", provider_id="p1")
    gen_prov = {"name": "gen", "protocol": "openai_chat", "model": "gpt-4o", "is_judge": True, "is_vision": False}
    state = {
        "kind": "recaptcha_grid",
        "url": "https://example.test",
        "instruction": "Select crosswalks",
        "tiles": GRID_TILES,
        "shot": {"image_b64": base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 16).decode(), "image_mime": "image/jpeg"},
    }
    picked = asyncio.run(orch._judge_pick_tiles(run, gen_prov, instruction="Select crosswalks", state=state))
    assert picked["ok"] is True
    # P1-3: Non-is_vision generic judge still receives the image via vision_complete.
    assert orch.llm_gw.vision_complete.await_count == 1
    assert picked["tiles"] == [2]
    assert picked["probabilities"][0] < 0.5
    assert picked["probabilities"][1] < 0.5
    # Uncertain tile_1 (confidence 0.0) keeps overall confidence < 0.55 so vision confirms.
    assert picked["confidence"] < 0.55


def test_judge_pick_tiles_rejects_empty_or_incomplete_answers_and_confirms_borderline(tmp_path: Path) -> None:
    """P1-1: Missing answers must trigger vision fallback instead of clicking submit with confidence=1.0."""
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, vision={"name": "vis", "protocol": "openai_chat", "model": "v"}, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._vision_pick_tiles = AsyncMock(return_value={"ok": True, "tiles": [1]})  # type: ignore[method-assign]

    async def empty_judge(run: Any, provider: Any, *, state_text: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if "next_action" in questions:
            return {
                "ok": True,
                "model": "jev-latest",
                "source": "systemone",
                "provider": "jev",
                "answers": {"next_action": {"type": "choice", "choice": "vision", "confidence": 0.9, "probabilities": {}}},
            }
        return {"ok": True, "model": "jev-latest", "source": "systemone", "provider": "jev", "answers": {}}

    orch._judge_ask = empty_judge  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_p11", title="t", provider_id="p1")
    res = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert res["ok"] is True
    assert orch._vision_pick_tiles.await_count == 1
    apply_calls = [c for c in docker.calls if c["body"].get("action") == "apply"]
    assert apply_calls[0]["body"]["commands"][0] == {"action": "click_tile", "index": 1}

    # Borderline 0.56 probability corresponds to only 0.12 noul decisiveness confidence (< 0.55).
    async def borderline_judge(run: Any, provider: Any, *, state_text: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {
                "tile_0": {"type": "noul", "probability": 0.56, "value": True, "confidence": 0.12},
                "tile_1": {"type": "noul", "probability": 0.49, "value": False, "confidence": 0.02},
                "tile_2": {"type": "noul", "probability": 0.10, "value": False, "confidence": 0.80},
                "tile_3": {"type": "noul", "probability": 0.10, "value": False, "confidence": 0.80},
            },
        }

    orch._judge_ask = borderline_judge  # type: ignore[method-assign]
    picked = asyncio.run(
        orch._judge_pick_tiles(
            run,
            JUDGE_PROVIDER,
            instruction="Select",
            state={
                "tiles": GRID_TILES,
                "shot": {"image_b64": base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 16).decode()},
            },
        )
    )
    assert picked["ok"] is True
    assert picked["confidence"] == pytest.approx(0.02)
    assert picked["confidence"] < 0.55


def test_typesafe_systemone_role_isolation_and_partial_update_preserves_judge(tmp_path: Path) -> None:
    """P1-2 & P1-4: typesafe_systemone cannot become default/chat/vision/utility; omitting is_judge preserves it."""
    from host.backup_manager import export_encrypted_backup, import_encrypted_backup
    from host.llm_gateway import UnifiedLLMGateway

    store = HostStateStore(data_dir=tmp_path / "s1")
    jev = store.upsert_provider(
        name="jev",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.dev",
        model="jev-latest",
        api_key="ts-key-1",
        is_judge=True,
    )
    assert jev["is_default"] is False
    assert jev["is_judge"] is True
    assert store.get_provider("") is None

    with pytest.raises(ValueError):
        store.set_default_provider(jev["id"])
    with pytest.raises(ValueError):
        store.upsert_provider(
            name="bad-vision",
            protocol="typesafe_systemone",
            base_url="https://api.typesafe.dev",
            model="jev-latest",
            api_key="k",
            is_vision=True,
        )

    # Partial update without is_judge must preserve is_judge=True.
    renamed = store.upsert_provider(
        provider_id=jev["id"],
        name="jev-renamed",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.dev",
        model="jev-latest",
    )
    assert renamed["is_judge"] is True

    # Adding the first chat provider after typesafe_systemone automatically makes it default.
    chat = store.upsert_provider(
        name="chat",
        protocol="openai_chat",
        base_url="https://api.openai.com",
        model="gpt-4o",
        api_key="sk-chat-1",
    )
    assert chat["is_default"] is True
    assert store.get_provider("")["id"] == chat["id"]

    # Deleting the chat provider must NOT promote typesafe_systemone to default.
    store.delete_provider(chat["id"])
    assert store.get_provider(jev["id"])["is_default"] is False
    assert store.get_provider("") is None

    # Gateway fetch_models returns built-in System One catalog; chat/stream/vision reject judge-only protocol.
    gw = UnifiedLLMGateway()
    models = asyncio.run(gw.fetch_models(jev))
    assert any(m["id"] == "jev-latest" for m in models)
    with pytest.raises(ValueError, match="判断模型"):
        asyncio.run(gw.complete(jev, system_prompt="s", messages=[{"role": "user", "content": "hi"}]))

    # Backup merge synchronizes is_judge onto an existing matching provider when destination has no judge.
    enc = export_encrypted_backup(store, password="Passw0rd!123")
    store2 = HostStateStore(data_dir=tmp_path / "s2")
    store2.upsert_provider(
        provider_id=jev["id"],
        name="jev-renamed",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.dev",
        model="jev-latest",
        api_key="ts-key-1",
        is_judge=False,
    )
    import_encrypted_backup(store2, bundle=enc["bundle"], password="Passw0rd!123", mode="merge")
    restored_jev = store2.get_provider(jev["id"])
    assert restored_jev is not None
    assert restored_jev["is_judge"] is True
    assert restored_jev["is_default"] is False


def test_systemone_multi_key_pool_rotates_on_429() -> None:
    """P1-5: systemone_complete rotates through api_keys on 429 and updates key_pool health."""
    from host.llm_key_pool import _KeyRotationPool

    pool = _KeyRotationPool()
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = str(request.headers.get("authorization") or "")
        seen_auth.append(auth)
        if "key-alpha" in auth:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json={"model": "jev-latest", "answers": {"q": {"type": "noul", "noul": 0.92}}})

    prov = {
        "id": "prov_jev_multi",
        "protocol": "typesafe_systemone",
        "base_url": "https://api.typesafe.dev",
        "model": "jev-latest",
        "api_key": "ts-key-alpha-111",
        "api_keys": ["ts-key-alpha-111", "ts-key-beta-222"],
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = asyncio.run(
            systemone_complete(prov, state="s", questions={"q": {"type": "noul"}}, client=client, key_pool=pool)
        )
    finally:
        asyncio.run(client.aclose())
    assert res["ok"] is True
    assert len(seen_auth) == 2
    health = pool.pool_health("prov_jev_multi", prov["api_keys"])
    assert health == {"total": 2, "healthy": 1, "cooling": 1}


def test_driver_grid_not_overridden_by_stale_direct_history_and_judge_captcha_validation(tmp_path: Path) -> None:
    """P2-1 & P2-2: stale direct history must not click_anchor a grid; choice validates options; data URI strips prefix."""
    docker = _Docker("recaptcha_grid", GRID_TILES)
    orch = _make_orch(tmp_path, judge=JUDGE_PROVIDER)
    orch.docker_mgr = docker  # type: ignore[assignment]
    orch._decide_captcha_route = lambda url, kind, sitekey="": {  # type: ignore[method-assign]
        "site": "example.test",
        "path": "direct",
        "source": "history",
        "confidence": 0.9,
    }

    async def grid_judge(run: Any, provider: Any, *, state_text: str, questions: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if "next_action" in questions:
            return {
                "ok": True,
                "model": "jev-latest",
                "source": "systemone",
                "provider": "jev",
                "answers": {"next_action": {"type": "choice", "choice": "vision", "confidence": 0.95, "probabilities": {}}},
            }
        return {
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {
                name: {"type": "noul", "probability": 0.9 if name == "tile_0" else 0.1, "value": name == "tile_0", "confidence": 0.8}
                for name in questions
            },
        }

    orch._judge_ask = grid_judge  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_p21", title="t", provider_id="p1")
    drv_res = asyncio.run(orch._captcha_driver(run, "s", {"action": "solve", "max_rounds": 2}))
    assert drv_res["ok"] is True
    apply_calls = [c for c in docker.calls if c["body"].get("action") == "apply"]
    assert apply_calls[0]["body"]["commands"][0] == {"action": "click_tile", "index": 0}

    # P2-2a: _judge_captcha rejects out-of-range choice answer.
    orch._judge_ask = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "ok": True,
            "model": "jev-latest",
            "source": "systemone",
            "provider": "jev",
            "answers": {"answer": {"type": "choice", "choice": "invented_option", "confidence": 0.9}},
        }
    )
    bad_choice = asyncio.run(
        orch._judge_captcha(
            run,
            "s",
            {"kind": "choice", "question": "Pick one", "options": ["opt_a", "opt_b"], "include_screenshot": False},
        )
    )
    assert bad_choice["ok"] is False
    assert bad_choice["reason"] == "bad_judge_answer"

    # P2-2b: build_systemone_request strips Data URI prefix and rejects invalid base64 strictly.
    raw_jpeg = b"\xff\xd8\xff\xe0" + b"abcd" * 4
    _, files = build_systemone_request(
        model="jev-latest",
        state="s",
        questions={"q": {"type": "noul"}},
        image_b64="data:image/png;base64," + base64.b64encode(raw_jpeg).decode("ascii"),
    )
    assert files is not None
    assert files["asset-0"][1] == raw_jpeg
    assert files["asset-0"][2] == "image/png"
    with pytest.raises(JudgeError) as bad_b64:
        build_systemone_request(
            model="jev-latest",
            state="s",
            questions={"q": {"type": "noul"}},
            image_b64="!!!NOTBASE64!!!",
        )
    assert bad_b64.value.code == "bad_image"

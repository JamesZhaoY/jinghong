from __future__ import annotations

import base64
import json
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from host.executions import build_execution_router, compare_executions, evaluate_rules, validate_rules
from host.state_db import HostStateStore


def _turn(execution_id: str, offset: int = 0, final: str = "completed") -> list[dict]:
    events = [
        {"kind": "user_message", "content": "check"},
        {"kind": "tool_end", "tool": "protocol_http_request", "ok": True, "tool_call_id": "call_a",
         "result_preview": '{"status_code":200,"json":{"items":[{"count":3}]}}'},
        {"kind": "assistant_message", "content": "done"},
        {"kind": "task_validation", "report": {"total": 1, "passed": 1, "ok": True}},
        {"kind": "status_change", "status": final},
    ]
    return [dict(event, event_seq=index, ts=float(index), execution_id=execution_id)
            for index, event in enumerate(events, start=offset + 1)]


def _save(store: HostStateStore, events: list[dict], rid: str = "run_exec", status: str = "completed") -> None:
    store.save_agent_run(rid, title="test", provider_id="p", status=status, messages=[], events=events)


def _client(store: HostStateStore) -> TestClient:
    app = FastAPI()
    app.include_router(build_execution_router(SimpleNamespace(store=store)))
    return TestClient(app)


def test_operator_rules_check_observed_results_not_claims(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    events = _turn("ex1")
    rules = [
        {"name": "reply", "kind": "contains", "expected": "done"},
        {"name": "length", "kind": "answer_min_chars", "expected": "4"},
        {"name": "method", "kind": "tool_succeeded", "tool": "protocol_http_request"},
        {"name": "status", "kind": "http_status", "expected": "200"},
        {"name": "field", "kind": "json_equals", "path": "json.items.0.count", "expected": "3"},
        {"name": "limit", "kind": "tool_limit", "expected": "1"},
    ]
    result = evaluate_rules(store, "run_exec", events, rules)
    assert result["ok"] and result["passed"] == len(rules)
    assert result["checks"][3]["evidence_tool_call_id"] == "call_a"
    events[1]["result_preview"] = '{"status_code":500}'
    result = evaluate_rules(store, "run_exec", events, [*rules, {"kind": "manual", "name": "review"}])
    assert not result["ok"] and result["required_failed"] == 3
    assert result["checks"][3]["status"] == "failed"
    assert result["checks"][4]["status"] == "unverified"
    assert result["checks"][-1]["status"] == "manual"
    events[1]["result_preview"] = '{"status_code":200,"json":'
    assert not evaluate_rules(store, "run_exec", events, rules)["ok"]
    events[1].update(result_preview='{"status_code":200}', result_truncated=True)
    assert evaluate_rules(store, "run_exec", events, rules)["checks"][3]["status"] == "unverified"
    for invalid in (rules * 4, [{"kind": "http_status", "name": "http", "expected": "0"}],
                    [{"kind": "regex", "name": "test", "expected": ".*"}], [{"kind": "tool_succeeded", "name": "test"}]):
        with pytest.raises(ValueError):
            validate_rules(invalid)


def test_file_check_confined_to_task(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    workspace = store.sandbox_root / "workspace"
    here = workspace / "run_exec"
    here.mkdir()
    there = workspace / "run_other"
    there.mkdir()
    (there / "out.txt").write_text("outside")
    (here / "report.txt").write_text("result")
    (here / "outside").symlink_to(there)
    (here / "link").symlink_to(there / "out.txt")

    def check(path: str) -> bool:
        return evaluate_rules(store, "run_exec", [], [{"kind": "file_exists", "name": "doc", "path": path}])["ok"]

    assert check("report.txt") and check("/sandbox/workspace/run_exec/report.txt")
    assert not check("/sandbox/workspace/run_other/out.txt")
    assert not check("outside/out.txt") and not check("link")
    with pytest.raises(ValueError):
        check("../run_other/out.txt")
    with pytest.raises(ValueError):
        check("/sandbox/tmp/run_exec/secret.txt")


def test_independent_turns_readonly_recheck_and_baseline(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    events = _turn("first")
    _save(store, events)
    _save(store, events + _turn("second", 5))
    fork = _turn("fork", final="error")
    fork[0]["parent_execution_id"] = "second"
    fork[1]["ok"] = False
    fork[1]["error_kind"] = "tool"
    _save(store, fork, "run_other", "error")
    with _client(store) as client:
        rows = client.get("/api/agent/runs/run_exec/executions").json()["items"]
        assert [row["execution_id"] for row in rows] == ["second", "first"]
        assert all(row["summary"]["tools"] == 1 for row in rows)
        assert client.get("/api/executions/first").json()["timeline"][1]["tool_call_id"] == "call_a"
        assert client.get("/api/executions/fork").json()["parent_execution_id"] == "second"
        assert client.put("/api/executions/first/baseline", json={"enabled": True}).status_code == 200
        assert client.get("/api/executions/baselines").json()["items"][0]["execution_id"] == "first"
        assert "failures" in compare_executions(store, "fork", "first")["regressions"]
        payload = {"rules": [{"kind": "contains", "name": "reply", "expected": "done"}]}
        assert client.post("/api/executions/first/recheck", json=payload).json()["ok"]
        partial = client.post("/api/executions/first/recheck", json={**payload, "through_seq": 2}).json()
        assert not partial["ok"] and partial["checks"][0]["status"] == "unverified"
        assert client.get("/api/executions/first").json()["summary"]["validation"] == "passed"
        assert client.get("/api/executions/first/compare/notfound").status_code == 404
        assert client.get("/api/executions/fork").json()["summary"]["cause"] == "tool"


def test_trimmed_history_and_legacy_migration(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    _save(store, _turn("ex1"), status="running")
    events = [{"kind": "tool_end", "event_seq": seq, "ts": float(seq), "execution_id": "ex1", "ok": True}
              for seq in range(6, 341)]
    _save(store, events)
    _save(store, [], "run_legacy")
    old = [{"kind": "user_message", "content": "first"}, {"kind": "user_message", "content": "second"}]
    with store._connect() as conn:
        conn.execute("UPDATE agent_runs SET events_json=? WHERE id='run_legacy'", (json.dumps(old),))
    with _client(store) as client:
        detail = client.get("/api/executions/ex1").json()
        assert not detail["history_available"] and len(detail["timeline"]) == 340
        before = client.get("/api/agent/runs/run_legacy/executions").json()
        assert len(before["items"]) == 2
        assert client.get("/api/agent/runs/run_legacy/executions").json() == before
        _save(store, [{"kind": "status_change", "status": "completed", "event_seq": 3}, *_turn("new", 3)], "run_legacy")
        rows = client.get("/api/agent/runs/run_legacy/executions").json()["items"]
        assert len(rows) == 3 and rows[0]["execution_id"] == "new"


def test_signoff_is_immutable_and_audited_separately(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    events = _turn("manual", 5, "validation_failed")
    events[3]["report"] = evaluate_rules(store, "run_exec", events, [{"name": "review", "kind": "manual"}])
    _save(store, [*_turn("first"), *events], status="validation_failed")
    url = "/api/executions/manual/signoff"
    with _client(store) as client:
        assert client.post("/api/executions/first/signoff", json={"approved": True}).status_code == 409
        assert client.post(url, json={"approved": "true"}).status_code == 422
        response = client.post(url, json={"approved": True})
        assert response.is_success and response.json()["approved"] == 1
        assert client.post(url, json={"approved": False}).status_code == 409
        detail = client.get("/api/executions/manual").json()
        assert detail["signoff"] == response.json()
        assert detail["summary"]["validation"] == "manual" and detail["status"] == "validation_failed"
        assert store.list_audit_logs(category="execution", action="signoff")["total"] == 1


def test_delivery_redacts_vault_data_and_discards_free_text(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    secret = secrets.token_hex(18)
    store.create_vault_entry(site="example.org", kind="api_key", label="test", account="demo", secret=secret)
    events = _turn("private")
    events[0]["content"] = "inspect " + secret
    events[2]["content"] = "reply " + secret
    events[3]["report"]["checks"] = [{"name": "name " + secret, "evidence": secret}]
    _save(store, events)
    with _client(store) as client:
        response = client.get("/api/executions/private")
        assert response.is_success and secret not in response.text
        assert response.json()["prompt"].startswith("inspect ")
    with store._connect() as conn:
        index = conn.execute("SELECT * FROM task_executions").fetchone()
        assert secret not in str(dict(index)) and "reply " not in str(dict(index))


def test_keyframes_opt_in_and_cascade(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    _save(store, _turn("ex1"))
    raw = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    url = "/api/executions/ex1/frames/2"
    with _client(store) as client:
        assert client.post(url, content=raw).status_code == 400
        assert client.post(url + "?confirmed=true", content=b"<svg/>").status_code == 422
        assert client.post(url + "?confirmed=true", content=raw).is_success
        frame = client.get(url)
        assert frame.content == raw and frame.headers["cache-control"] == "no-store"
        assert client.get("/api/executions/ex1").json()["frames"] == [2]
        store.delete_agent_run("run_exec")
        assert client.get(url).status_code == 404
        assert client.get("/api/executions/ex1").status_code == 404

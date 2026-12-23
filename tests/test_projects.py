"""Local project and task-template contracts."""

from pathlib import Path
import secrets
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from host.project_service import build_project_router
from host.state_db import HostStateStore


@pytest.fixture
def projects(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_project_router(SimpleNamespace(store=store)))
    with TestClient(app, base_url="http://testserver/api/") as client:
        yield client, store
    store.reset_connections()


def test_associations_are_reversible_and_keep_originals(projects):
    client, store = projects
    payload = {"name": "QA", "environments": [{"name": "Stage", "url": "https://docs.example.org"}]}
    project = client.post("projects", json=payload).json()["id"]
    other = client.post("projects", json={"name": "Other"}).json()["id"]
    root = f"projects/{project}"
    assert client.put(root, json={**payload, "version": 1}).status_code == 200
    assert client.put(root, json={**payload, "version": 1}).status_code == 409
    assert client.post(root + "/runs", json={"run_id": "missing"}).status_code == 404
    document = store.create_document(site="unit.test", title="Checklist", body_md="not in list")
    source = store.create_source_script(title="Example", code="print('test')")
    store.save_agent_run("run_test", title="Test", provider_id="", status="completed", messages=[], events=[])
    for kind, key in [("runs", "run_test"), ("documents", document["id"]), ("sources", source["id"])]:
        endpoint = f"{root}/resources/{kind}"
        assert client.get(endpoint + "?linked=false").json()["items"][0]["id"] == key
        assert client.put(endpoint + "/" + key).status_code == 200
        assert client.put(endpoint + "/" + key).status_code == 200
        result = client.get(endpoint).json()["items"]
        assert len(result) == 1 and result[0]["id"] == key
        assert {"messages", "code", "body_md"}.isdisjoint(result[0])
        assert not client.get(f"projects/{other}/resources/{kind}").json()["items"]
        assert client.delete(endpoint + "/" + key).status_code == 200
        assert not client.get(endpoint).json()["items"]
        assert client.put(endpoint + "/" + key).status_code == 200
    assert client.get(root + "/resources/vault").status_code == 422
    assert client.delete(root + "?version=1").status_code == 409
    assert client.delete(root + "?version=2").status_code == 200
    assert store.get_agent_run_meta("run_test")
    assert store.get_document(document["id"])
    assert store.get_source_script(source["id"])
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM project_runs").fetchone()[0] == 0


def test_execution_association_respects_manual_removal_and_reload(projects):
    client, store = projects
    assert client.get("projects").json() == {"projects": []}
    assert client.get("task-templates").json() == {"templates": []}
    project = client.post("projects", json={"name": "Stage"}).json()["id"]
    build_project_router(SimpleNamespace(store=store))
    base = f"projects/{project}/resources/runs"
    assert client.get(base).json() == {"items": [], "more": False}
    event = {"kind": "user_message", "content": "QA", "execution_id": "exec_test", "project_id": project}

    def persist():
        store.save_agent_run("run_linked", title="QA", provider_id="", status="running", messages=[], events=[event])

    persist()
    assert client.get(base).json()["items"][0]["id"] == "run_linked"
    assert client.delete(base + "/run_linked").status_code == 200
    persist()
    assert client.get(base).json()["items"] == []
    event["execution_id"] = "exec_next"
    persist()
    assert client.get("projects").json()["projects"][0]["run_count"] == 1


def test_template_preview_uses_typed_parameters_no_execution(projects):
    client, store = projects
    project = client.post("projects", json={"name": "Docs"}).json()["id"]
    payload = {
        "project_id": project, "name": "Review", "prompt": "Report {{版本}} for {{site}} · {{mobile}}",
        "parameters": [{"name": "版本"}, {"name": "site", "kind": "url"}, {"name": "mobile", "kind": "boolean"},
                       {"name": "status", "kind": "number"}],
        "rules": [{"name": "Status", "kind": "http_status", "expected": "{{status}}"}],
        "max_tokens": 1200,
    }
    result = client.post("task-templates", json=payload).json()
    base = "task-templates/" + result["id"]
    values = {"版本": "2.1", "site": "https://docs.example.org", "mobile": "true", "status": "204"}
    preview = client.post(base + "/preview", json={"version": 1, "values": values}).json()
    assert preview["prompt"] == "Report 2.1 for https://docs.example.org · true"
    assert preview["rules"][0]["expected"] == "204"
    assert preview["policy"] == "readonly" and preview["max_tokens"] == 1200
    assert preview["project_id"] == project and preview["template_id"] == result["id"]
    assert not store.list_agent_runs()
    assert values["site"] not in client.get(base).text
    for invalid in [{}, {**values, "mobile": "maybe"}, {**values, "status": "900"}, {**values, "site": "file:/path"},
                    {**values, "status": "NaN"}, {**values, "版本": "{{site}}"}, {**values, "extra": "x"}]:
        assert client.post(base + "/preview", json={"version": 1, "values": invalid}).status_code == 400
    assert client.put(base, json={**payload, "version": 1, "name": "Update"}).json()["version"] == 2
    assert client.put(base, json={**payload, "version": 1}).status_code == 409
    assert client.post(base + "/preview", json={"version": 1, "values": values}).status_code == 409
    assert client.get(base + "/revisions/1").json()["name"] == "Review"
    assert client.get(base).json()["template"]["name"] == "Update"
    assert client.get("task-templates?project_id=" + project).json()["templates"][0]["id"] == result["id"]
    assert client.delete(f"projects/{project}?version=1").status_code == 200
    assert not client.get(base).json()["template"]["project_id"]
    assert client.delete(base + "?version=1").status_code == 409
    assert client.delete(base + "?version=2").status_code == 200
    assert client.get(base + "/revisions/1").status_code == 404


def test_draft_excludes_references_and_secrets(projects):
    client, store = projects
    secret = secrets.token_hex(16)
    store.create_vault_entry(site="unit.test", kind="api_key", label="Key", account="", secret=secret)
    rule = {"name": "Size", "kind": "answer_min_chars", "expected": "25"}
    store.save_agent_run("run_draft", title="Check", provider_id="", status="completed", messages=[], events=[
        {"kind": "user_message", "content": "Before"},
        {"kind": "user_message", "content": "Check " + secret + "\n\n[操作员手动引用] injected", "rules": [rule],
         "references": [{"id": "private"}], "attachments": ["internal"]},
    ])
    draft = client.get("task-templates/from-run/run_draft")
    assert draft.json()["rules"] == [rule]
    assert draft.json()["prompt"] == "Check [redacted]"
    assert "references" not in draft.json() and "attachments" not in draft.json()
    assert client.post("task-templates", json={"name": "test", "prompt": secret}).status_code == 400
    assert client.post("task-templates", json={"name": "test", "prompt": "{{vault:x}}"}).status_code == 400
    assert client.post("task-templates", json={"name": "test", "prompt": "{{unknown}}"}).status_code == 400
    assert client.post("task-templates", json={"name": "test", "prompt": "ok", "permissions": ["documents"]}).status_code == 422
    assert client.post("projects", json={"name": "Example", "environments": [{"name": "test", "url": "https://example.test/?token=abc"}]}).status_code == 400


def test_late_vault_entry_masks_older_template_and_project(projects):
    client, store = projects
    secret = secrets.token_hex(16)
    assert client.post("projects", json={"name": "Notes", "description": secret}).status_code == 200
    template = client.post("task-templates", json={"name": "Review", "prompt": secret}).json()
    base = "task-templates/" + template["id"]
    store.create_vault_entry(site="unit.test", kind="api_key", label="Test", account="", secret=secret)
    for endpoint in ["projects", base, base + "/revisions/1"]:
        response = client.get(endpoint)
        assert response.status_code == 200 and secret not in response.text
    assert client.post(base + "/preview", json={"version": 1}).status_code == 400

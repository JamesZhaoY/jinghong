import json
import secrets

import httpx
import pytest

from host.app import create_workbench_app


@pytest.mark.asyncio
async def test_archive_groups_existing_assets_and_only_exposes_safe_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    store.create_document(site="unit.test", title="Test", source_run_id="run_link", body_md="hidden body")
    store.create_source_script(site="unit.test", title="Sample", code="print('private source')", source_run_id="run_link")
    secret = secrets.token_hex(16)
    store.create_vault_entry(site="https://UNIT.test/path?private-query", kind="account", label="private label",
                             account="private account", secret=secret)
    store.create_document(site="qa.unit.test", title="Child", body_md="test")
    for key, title in [("run_link", "QA " + secret), ("run_domain", "Check unit.test"),
                       ("run_other", "qa.unit.test"), ("run_mail", "user@unit.test")]:
        store.save_agent_run(key, title=title, provider_id="", status="completed", messages=[], events=[])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/site-archive")
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        rows = {row["site"]: row for row in response.json()["sites"]}
        assert not response.json()["runs"]
        assert set(rows) == {"unit.test", "qa.unit.test"}
        assert rows["qa.unit.test"]["runs"] == 1
        assert rows["unit.test"]["runs"] == 2
        assert all(rows["unit.test"][key] == 1 for key in ("docs", "sources", "vault"))
        detail = (await client.get("/api/site-archive?site=UNIT.TEST")).json()
        assert {item["id"] for item in detail["runs"]} == {"run_link", "run_domain"}
        for content in (response.text, json.dumps(detail)):
            assert secret not in content and "private" not in content and "hidden body" not in content
        assert (await client.get("/api/site-archive?site=unknown.test")).json() == {"sites": [], "runs": []}
        assert (await client.get("/api/vault/entries?domain=qa.unit.test")).json()["entries"] == []
        matches = await client.get("/api/vault/entries?domain=unit.test")
        assert len(matches.json()["entries"]) == 1 and secret not in matches.text
    store.reset_connections()

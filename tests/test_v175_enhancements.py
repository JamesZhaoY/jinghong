from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.llm_gateway import UnifiedLLMGateway
from host.state_db import HostStateStore
from host.workflow_plan import compute_plan_summary


def test_compute_plan_summary_distinguishes_completed_and_skipped() -> None:
    partial_plan = {
        "goal": "分析目标",
        "revision": 2,
        "steps": [
            {"id": "s1", "title": "步骤1", "status": "completed", "depends_on": []},
            {"id": "s2", "title": "步骤2", "status": "skipped", "depends_on": ["s1"]},
            {"id": "s3", "title": "步骤3", "status": "skipped", "depends_on": ["s2"]},
            {"id": "s4", "title": "步骤4", "status": "skipped", "depends_on": ["s3"]},
        ],
    }
    summary = compute_plan_summary(partial_plan)
    assert summary["total"] == 4
    assert summary["completed"] == 1
    assert summary["skipped"] == 3
    assert summary["done"] == 4
    assert summary["percent"] == 25
    assert summary["completion_percent"] == 25
    assert summary["progress_percent"] == 100
    assert summary["outcome"] == "partial"

    all_skipped = compute_plan_summary(
        {"steps": [{"id": "s1", "title": "A", "status": "skipped"}]}
    )
    assert all_skipped["percent"] == 0
    assert all_skipped["progress_percent"] == 100
    assert all_skipped["outcome"] == "all_skipped"

    all_done = compute_plan_summary(
        {"steps": [{"id": "s1", "title": "A", "status": "completed"}]}
    )
    assert all_done["percent"] == 100
    assert all_done["outcome"] == "completed"


def test_orchestrator_event_seq_is_monotonic_across_records_and_recovery(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "state.db")
    broadcasts: list[tuple[str, dict[str, Any]]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=None,  # type: ignore[arg-type]
        mail_gw=None,  # type: ignore[arg-type]
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda ev, data: broadcasts.append((ev, data)),
    )

    run = ActiveRunState(run_id="run_seq_1", title="Seq test", provider_id="", status="running")
    orch._record_event(run, "user_message", {"content": "hello"})
    orch._record_event(run, "assistant_message", {"content": "world"})
    assert [ev["event_seq"] for ev in run.events] == [1, 2]
    assert [b[1]["event_seq"] for b in broadcasts] == [1, 2]
    assert AgentOrchestrator._next_event_seq_seed(run.events) == 2

    store.save_agent_run(
        "run_seq_recover",
        title="Recover seq",
        provider_id="",
        status="running",
        messages=[{"role": "user", "content": "hi"}],
        events=[
            {"kind": "user_message", "ts": 100.0, "event_seq": 1, "content": "hi"},
            {"kind": "tool_start", "ts": 101.0, "event_seq": 2, "call_id": "c1", "tool": "http_probe"},
        ],
    )
    recovered = orch.recover_interrupted_runs()
    assert recovered >= 1
    saved = store.get_agent_run("run_seq_recover")
    assert saved is not None
    seqs = [int(ev.get("event_seq") or 0) for ev in saved["events"]]
    assert seqs == [1, 2, 3, 4]


def test_global_search_covers_entities_and_never_exposes_or_matches_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        store: HostStateStore = app.state.store

        store.save_agent_run(
            "run_acme_1",
            title="Acme Auth Flow Research",
            provider_id="",
            status="completed",
            messages=[],
            events=[],
        )
        store.create_document(
            site="acme.example.com",
            title="Acme Token Exchange Protocol",
            summary="Covers OAuth PKCE flow",
            body_md="# Details",
            tags=["oauth", "acme"],
        )
        store.create_source_script(
            site="acme.example.com",
            title="Acme Login Runner",
            filename="acme_login.py",
            language="python",
            description="Automated login test",
            code="print('hello')",
            tags=["acme"],
        )
        store.create_vault_entry(
            site="acme.example.com",
            kind="account",
            label="Acme Staging Admin",
            account="admin@acme.example.com",
            secret="SUPER_SECRET_PASSWORD_XYZ_999",
            note="staging account",
        )
        store.create_vault_entry(
            site="billing.acme.example.com",
            kind="bank_card",
            label="Acme Test Card",
            account="",
            card_number="4242424242424242",
            card_expiry="12/29",
            card_cvv="731",
            note="sandbox visa",
        )

        resp = client.get("/api/search", params={"q": "acme", "limit": 6})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["runs"]) == 1
        assert len(data["documents"]) == 1
        assert len(data["sources"]) == 1
        assert len(data["vault"]) == 2
        payload_str = resp.text
        assert "SUPER_SECRET_PASSWORD_XYZ_999" not in payload_str
        assert "4242424242424242" not in payload_str

        def _strip_volatile(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: _strip_volatile(v)
                    for k, v in obj.items()
                    if k not in ("id", "created_at", "updated_at", "last_used_at", "ts")
                }
            if isinstance(obj, list):
                return [_strip_volatile(v) for v in obj]
            return obj

        assert "731" not in json.dumps(_strip_volatile(data), ensure_ascii=False)
        for item in data["vault"]:
            assert "secret" not in item
            assert "secret_enc" not in item
            assert "card_secret" not in item

        # Searching directly by plaintext secret or CVV must return zero vault hits
        secret_resp = client.get("/api/search", params={"q": "SUPER_SECRET_PASSWORD_XYZ_999"})
        assert secret_resp.status_code == 200
        assert secret_resp.json()["vault"] == []

        cvv_resp = client.get("/api/search", params={"q": "731"})
        assert cvv_resp.status_code == 200
        assert cvv_resp.json()["vault"] == []

        # SQL LIKE wildcards must be escaped literally
        wild_resp = client.get("/api/search", params={"q": "%"})
        assert wild_resp.status_code == 200
        assert wild_resp.json()["runs"] == []
        assert wild_resp.json()["documents"] == []


def test_proposal_baseline_for_documents_sources_and_credential_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        store: HostStateStore = app.state.store

        existing_doc = store.create_document(
            site="alpha.io",
            title="Auth Guide",
            summary="v1 summary",
            body_md="# Auth v1\nold line",
            tags=["auth"],
        )
        existing_src = store.create_source_script(
            site="alpha.io",
            title="Alpha Signer",
            filename="sign_alpha.py",
            language="python",
            description="v1 signer",
            code="def sign():\n    return 1\n",
            tags=["alpha"],
        )

        # 1. Exact document baseline
        doc_prop = store.create_proposal(
            kind="document",
            title="Auth Guide",
            site="alpha.io",
            summary="v2 summary",
            payload={
                "site": "alpha.io",
                "title": "Auth Guide",
                "summary": "v2 summary",
                "body_md": "# Auth v2\nnew line",
            },
        )
        r_doc = client.get(f"/api/proposals/{doc_prop['id']}/baseline")
        assert r_doc.status_code == 200
        b_doc = r_doc.json()["baseline"]
        assert b_doc is not None
        assert b_doc["id"] == existing_doc["id"]
        assert b_doc["match_kind"] == "exact"
        assert b_doc["body_md"] == "# Auth v1\nold line"

        # 2. Same-site fallback document baseline
        doc_site_prop = store.create_proposal(
            kind="document",
            title="Completely New Doc Title",
            site="alpha.io",
            summary="new doc",
            payload={"site": "alpha.io", "title": "Completely New Doc Title", "body_md": "hello"},
        )
        r_site = client.get(f"/api/proposals/{doc_site_prop['id']}/baseline")
        assert r_site.status_code == 200
        assert r_site.json()["baseline"]["match_kind"] == "same_site"
        assert r_site.json()["baseline"]["id"] == existing_doc["id"]

        # 3. Exact source_code baseline by (site, filename)
        src_prop = store.create_proposal(
            kind="source_code",
            title="Alpha Signer Updated",
            site="alpha.io",
            summary="updated signer",
            payload={
                "site": "alpha.io",
                "title": "Alpha Signer Updated",
                "filename": "sign_alpha.py",
                "language": "python",
                "code": "def sign():\n    return 2\n",
            },
        )
        r_src = client.get(f"/api/proposals/{src_prop['id']}/baseline")
        assert r_src.status_code == 200
        b_src = r_src.json()["baseline"]
        assert b_src is not None
        assert b_src["id"] == existing_src["id"]
        assert b_src["match_kind"] == "exact"
        assert b_src["code"] == "def sign():\n    return 1\n"

        # 4. Credential proposal MUST always return baseline: None
        cred_prop = store.create_proposal(
            kind="credential",
            title="Alpha Secret",
            site="alpha.io",
            summary="credential",
            payload={"site": "alpha.io", "label": "Alpha Secret", "kind": "api_key", "account": "k1"},
            secret="TOP_SECRET_API_KEY",
        )
        r_cred = client.get(f"/api/proposals/{cred_prop['id']}/baseline")
        assert r_cred.status_code == 200
        assert r_cred.json()["baseline"] is None

        # 5. Missing proposal returns 404
        r_404 = client.get("/api/proposals/prop_does_not_exist/baseline")
        assert r_404.status_code == 404


def test_new_endpoints_require_auth_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path / "data_auth")
    with TestClient(app) as client:
        assert client.get("/api/search", params={"q": "test"}).status_code == 401
        assert client.get("/api/proposals/prop_x/baseline").status_code == 401


def test_stop_run_fallback_stamps_monotonic_event_seq_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data_stop")
    with TestClient(app) as client:
        store: HostStateStore = app.state.store
        store.save_agent_run(
            "run_orphan_stop",
            title="Orphan Stop Test",
            provider_id="",
            status="running",
            messages=[{"role": "user", "content": "run"}],
            events=[
                {"kind": "user_message", "ts": 100.0, "event_seq": 1, "content": "run"},
                {"kind": "thinking", "ts": 101.0, "event_seq": 2},
            ],
        )
        r1 = client.post("/api/agent/runs/run_orphan_stop/stop")
        assert r1.status_code == 200
        saved1 = store.get_agent_run("run_orphan_stop")
        assert saved1 is not None and saved1["status"] == "stopped"
        assert [ev.get("event_seq") for ev in saved1["events"]] == [1, 2, 3]

        # Stopping an already-stopped run must not append duplicate status_change events
        r2 = client.post("/api/agent/runs/run_orphan_stop/stop")
        assert r2.status_code == 200
        saved2 = store.get_agent_run("run_orphan_stop")
        assert saved2 is not None
        assert [ev.get("event_seq") for ev in saved2["events"]] == [1, 2, 3]


def test_baseline_normalization_recency_generic_filenames_and_siteless_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data_edge")
    with TestClient(app) as client:
        store: HostStateStore = app.state.store

        # 1. URL-formatted document site normalizes to match archived domain
        doc_old = store.create_document(
            site="beta.example.com",
            title="Login Protocol",
            summary="v1",
            body_md="old body",
            tags=["auth"],
        )
        # Edit doc_old body_md to bump version=2, then create a newer approved-style doc_new (version=1, newer updated_at)
        doc_old_v2 = store.update_document(doc_old["id"], {"body_md": "old body edited"})
        assert doc_old_v2 is not None and doc_old_v2["version"] == 2
        doc_new = store.create_document(
            site="beta.example.com",
            title="Login Protocol",
            summary="v2 newer",
            body_md="newer body",
            tags=["auth"],
        )
        url_prop = store.create_proposal(
            kind="document",
            title="Login Protocol",
            site="https://beta.example.com/login",
            summary="v3",
            payload={
                "site": "https://beta.example.com/login",
                "title": "Login Protocol",
                "body_md": "v3 body",
            },
        )
        b_url = client.get(f"/api/proposals/{url_prop['id']}/baseline").json()["baseline"]
        assert b_url is not None
        assert b_url["match_kind"] == "exact"
        assert b_url["id"] == doc_new["id"]

        # 2. Generic script.py filename does NOT preempt exact (site, title) match
        src_login = store.create_source_script(
            site="beta.example.com",
            title="登录脚本",
            filename="script.py",
            language="python",
            code="print('login')",
        )
        store.create_source_script(
            site="beta.example.com",
            title="验证码脚本",
            filename="script.py",
            language="python",
            code="print('captcha')",
        )
        p_login = store.create_proposal(
            kind="source_code",
            title="登录脚本",
            site="beta.example.com",
            summary="update login",
            payload={
                "site": "beta.example.com",
                "title": "登录脚本",
                "filename": "script.py",
                "code": "print('login v2')",
            },
        )
        b_login = client.get(f"/api/proposals/{p_login['id']}/baseline").json()["baseline"]
        assert b_login is not None
        assert b_login["match_kind"] == "exact"
        assert b_login["id"] == src_login["id"]

        # 2b. Generic script.py with brand-new title falls back to same_site (never mislabeled exact)
        p_new_generic = store.create_proposal(
            kind="source_code",
            title="全新未归档脚本",
            site="beta.example.com",
            summary="brand new",
            payload={
                "site": "beta.example.com",
                "title": "全新未归档脚本",
                "filename": "script.py",
                "code": "print('brand new')",
            },
        )
        b_new_generic = client.get(f"/api/proposals/{p_new_generic['id']}/baseline").json()["baseline"]
        assert b_new_generic is not None
        assert b_new_generic["match_kind"] == "same_site"

        # 3. Siteless proposal does NOT cross-match site-scoped archive
        p_siteless = store.create_proposal(
            kind="source_code",
            title="登录脚本",
            site="",
            summary="siteless",
            payload={"site": "", "title": "登录脚本", "filename": "script.py", "code": "print('x')"},
        )
        assert client.get(f"/api/proposals/{p_siteless['id']}/baseline").json()["baseline"] is None

        # 3b. Approved proposal excludes itself and any archive created after its reviewed_at
        p_hist1 = store.create_proposal(
            kind="document",
            title="History Series",
            site="gamma.io",
            summary="s1",
            payload={"site": "gamma.io", "title": "History Series", "body_md": "first"},
        )
        approved1 = store.approve_proposal(p_hist1["id"], expected_hash=p_hist1["content_hash"])
        p_hist2 = store.create_proposal(
            kind="document",
            title="History Series",
            site="gamma.io",
            summary="s2",
            payload={"site": "gamma.io", "title": "History Series", "body_md": "second"},
        )
        approved2 = store.approve_proposal(p_hist2["id"], expected_hash=p_hist2["content_hash"])
        assert approved1["target_id"] != approved2["target_id"]
        # p_hist1 was the first doc on gamma.io, so its historical baseline must NOT be itself or the later approved2
        assert client.get(f"/api/proposals/{p_hist1['id']}/baseline").json()["baseline"] is None
        b_hist2 = client.get(f"/api/proposals/{p_hist2['id']}/baseline").json()["baseline"]
        assert b_hist2 is not None and b_hist2["id"] == approved1["target_id"]

        # 4. Global search JSON syntax characters do NOT false-match empty tags_json
        r_bracket = client.get("/api/search", params={"q": "["})
        assert r_bracket.status_code == 200
        assert r_bracket.json()["documents"] == []
        assert r_bracket.json()["sources"] == []

        # 5. Global search escapes underscore & backslash and clamps limit
        r_under = client.get("/api/search", params={"q": "_"})
        assert r_under.status_code == 200
        assert r_under.json()["documents"] == []
        r_bs = client.get("/api/search", params={"q": "\\"})
        assert r_bs.status_code == 200
        assert r_bs.json()["documents"] == []
        r_limit = client.get("/api/search", params={"q": "beta", "limit": 999})
        assert r_limit.status_code == 200
        assert len(r_limit.json()["documents"]) <= 20

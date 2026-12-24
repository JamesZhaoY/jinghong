import base64
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from host.state_db import HostStateStore


@pytest.fixture()
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    # 认证关闭时中间件直接放行，测试无需先走 /api/auth/setup。
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    return create_workbench_app(data_dir=tmp_path)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def store(app) -> HostStateStore:
    return app.state.store


def _create_vault_entry(client: TestClient, **overrides: Any) -> dict[str, Any]:
    payload = {
        "site": "northstar.example",
        "kind": "account",
        "label": "管理员账号",
        "account": "admin@northstar.example",
        "secret": "correct-horse-battery-staple",
        "note": "首登需改密",
        "status": "active",
    }
    payload.update(overrides)
    resp = client.post("/api/vault/entries", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["entry"]


def test_migration_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    first = HostStateStore(data_dir=tmp_path)
    first.create_vault_entry(
        site="northstar.example",
        kind="account",
        label="管理员账号",
        account="admin",
        secret="secret-value-123",
    )
    second = HostStateStore(data_dir=tmp_path)
    with second._lock, second._connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                "('vault_entries', 'research_documents', 'approval_proposals')"
            ).fetchall()
        }
    assert tables == {"vault_entries", "research_documents", "approval_proposals"}
    assert len(second.list_vault_entries()) == 1


def test_vault_key_file_mode_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    HostStateStore(data_dir=tmp_path)
    key_path = tmp_path / "vault.key"
    assert key_path.exists()
    assert (key_path.stat().st_mode & 0o777) == 0o600

    env_key = "ab" * 32
    monkeypatch.setenv("JINGHONG_VAULT_KEY", env_key)
    env_store = HostStateStore(data_dir=tmp_path / "env")
    assert env_store._vault_master_key == bytes.fromhex(env_key)

    b64_key = base64.b64encode(b"k" * 32).decode("ascii")
    monkeypatch.setenv("JINGHONG_VAULT_KEY", b64_key)
    b64_store = HostStateStore(data_dir=tmp_path / "b64")
    assert b64_store._vault_master_key == b"k" * 32


def test_encryption_roundtrip_and_tamper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    store = HostStateStore(data_dir=tmp_path)
    plain = "p@ssw0rd-中文-🔐"
    token = store.encrypt_secret(plain)
    assert token.startswith("v1:")
    assert plain not in token
    assert store.decrypt_secret(token) == plain
    assert store.encrypt_secret("") == ""
    assert store.decrypt_secret("") == ""

    blob = bytearray(base64.b64decode(token[3:]))
    blob[20] ^= 0x01
    tampered = "v1:" + base64.b64encode(bytes(blob)).decode("ascii")
    with pytest.raises(ValueError):
        store.decrypt_secret(tampered)

    with pytest.raises(ValueError):
        store.decrypt_secret("not-a-valid-token")

    # 换一把主密钥也无法解开旧密文
    monkeypatch.setenv("JINGHONG_VAULT_KEY", "cd" * 32)
    other = HostStateStore(data_dir=tmp_path)
    with pytest.raises(ValueError):
        other.decrypt_secret(token)


def test_vault_entries_never_expose_secret(client: TestClient, app) -> None:
    entry = _create_vault_entry(client)
    secret = "correct-horse-battery-staple"
    assert "secret" not in entry
    assert "secret_enc" not in entry
    assert entry["has_secret"] is True
    assert entry["site"] == "northstar.example"
    assert entry["kind"] == "account"

    listed = client.get("/api/vault/entries").json()["entries"]
    assert len(listed) == 1
    assert "secret" not in listed[0] and "secret_enc" not in listed[0]
    assert secret not in str(listed)

    detail = client.get("/api/vault/entries", params={"q": "管理员"}).json()["entries"]
    assert len(detail) == 1
    assert "secret_enc" not in detail[0]

    sites = client.get("/api/vault/sites").json()["sites"]
    assert sites == [{"site": "northstar.example", "count": 1, "last_updated": entry["updated_at"]}]

    # patch 时 secret 传空字符串表示不改
    patched = client.patch(
        f"/api/vault/entries/{entry['id']}", json={"label": "管理员账号（改）", "secret": ""}
    ).json()["entry"]
    assert patched["label"] == "管理员账号（改）"
    assert "secret" not in patched

    # 只有 reveal 才拿到明文
    revealed = client.post(f"/api/vault/entries/{entry['id']}/reveal", json={"confirm": True})
    assert revealed.status_code == 200
    assert revealed.json()["entry"]["secret"] == secret

    with sqlite3.connect(app.state.store.db_path) as conn:
        rows = conn.execute(
            "SELECT category, action FROM audit_logs WHERE category = 'vault' AND action = 'reveal'"
        ).fetchall()
    assert rows

    assert client.delete(f"/api/vault/entries/{entry['id']}").json()["deleted"] is True
    assert client.get("/api/vault/entries").json()["entries"] == []
    assert client.patch("/api/vault/entries/missing", json={"label": "x"}).status_code == 404
    assert client.post("/api/vault/entries", json={"site": "", "label": "x"}).status_code == 400


def test_reveal_requires_confirmation(client: TestClient) -> None:
    entry = _create_vault_entry(client)
    assert client.post(f"/api/vault/entries/{entry['id']}/reveal", json={"confirm": False}).status_code == 400
    assert client.post(f"/api/vault/entries/{entry['id']}/reveal", json={}).status_code == 400

    locked = client.post("/api/vault/lock").json()
    assert locked["ok"] is True
    assert isinstance(locked["locked_at"], float)


def test_documents_list_omits_body_and_version_bumps(client: TestClient) -> None:
    tpl = client.get("/api/documents/template")
    assert tpl.status_code == 200
    assert "调研档案模板" in tpl.json()["template"]

    created = client.post(
        "/api/documents",
        json={
            "site": "northstar.example",
            "title": "登录流程",
            "summary": "支持邮箱登录",
            "body_md": "# 正文\n\n敏感内容不应出现在列表中",
            "tags": ["调研"],
            "confidence": "high",
            "evidence": ["ev-1"],
        },
    ).json()["document"]
    assert created["version"] == 1
    assert created["body_md"].startswith("# 正文")

    listed = client.get("/api/documents").json()
    assert len(listed["documents"]) == 1
    assert "body_md" not in listed["documents"][0]
    assert "敏感内容" not in str(listed["documents"])
    assert listed["documents"][0]["summary"] == "支持邮箱登录"
    assert listed["sites"] == [
        {"site": "northstar.example", "count": 1, "last_updated": created["updated_at"]}
    ]

    detail = client.get(f"/api/documents/{created['id']}").json()["document"]
    assert detail["body_md"].startswith("# 正文")

    same_body = client.patch(
        f"/api/documents/{created['id']}", json={"summary": "仅改摘要"}
    ).json()["document"]
    assert same_body["version"] == 1

    bumped = client.patch(
        f"/api/documents/{created['id']}", json={"body_md": "# 新正文"}
    ).json()["document"]
    assert bumped["version"] == 2

    assert client.get("/api/documents/missing").status_code == 404
    assert client.delete(f"/api/documents/{created['id']}").json()["deleted"] is True
    assert client.delete("/api/documents/missing").status_code == 404


def test_proposal_hash_mismatch_and_document_approval(client: TestClient, store: HostStateStore) -> None:
    proposal = store.create_proposal(
        kind="document",
        title="northstar 站点调研",
        site="northstar.example",
        summary="登录流程",
        payload={
            "site": "northstar.example",
            "title": "northstar 站点调研",
            "summary": "登录流程",
            "body_md": "# 结论\n\n支持邮箱登录。",
            "tags": ["调研"],
            "confidence": "high",
            "evidence": ["screenshot-1"],
        },
        run_id="run_001",
    )
    assert proposal["status"] == "pending"
    assert "secret_enc" not in proposal
    assert proposal["content_hash"]

    # 编辑后 hash 变化，用旧 hash 批准必须 409
    updated = client.patch(
        f"/api/proposals/{proposal['id']}",
        json={"payload": {**proposal["payload"], "body_md": "# 结论\n\n改为手机号登录。"}, "summary": "已更新"},
    ).json()["proposal"]
    assert updated["content_hash"] != proposal["content_hash"]
    stale = client.post(
        f"/api/proposals/{proposal['id']}/approve",
        json={"expected_hash": proposal["content_hash"], "note": "旧快照"},
    )
    assert stale.status_code == 409

    approved = client.post(
        f"/api/proposals/{proposal['id']}/approve",
        json={"expected_hash": updated["content_hash"], "note": "确认"},
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()["proposal"]
    assert body["status"] == "approved"
    assert body["target_id"].startswith("doc_")
    assert body["review_note"] == "确认"

    doc = client.get(f"/api/documents/{body['target_id']}").json()["document"]
    assert doc["body_md"] == "# 结论\n\n改为手机号登录。"
    assert doc["evidence"] == ["screenshot-1"]
    assert doc["source_run_id"] == "run_001"
    assert client.get("/api/proposals").json()["proposals"] == []

    # 已批准的提案不可重复批准
    assert (
        client.post(
            f"/api/proposals/{proposal['id']}/approve",
            json={"expected_hash": updated["content_hash"]},
        ).status_code
        == 400
    )
    assert client.post("/api/proposals/missing/approve", json={"expected_hash": "x"}).status_code == 404


def test_credential_proposal_creates_vault_entry(client: TestClient, store: HostStateStore) -> None:
    secret = "cred-9f8e7d6c5b4a"
    proposal = store.create_proposal(
        kind="credential",
        title="API Key",
        site="northstar.example",
        summary="只读 Key",
        payload={
            "site": "northstar.example",
            "kind": "api_key",
            "label": "只读 Key",
            "account": "readonly",
            "note": "90 天轮换",
        },
        secret=secret,
        agent_label="Researcher",
    )
    assert "secret_enc" not in proposal
    assert proposal["has_secret"] is True
    assert secret not in str(proposal)

    listed = client.get("/api/proposals").json()["proposals"]
    assert secret not in str(listed)
    assert "secret_enc" not in listed[0]
    assert listed[0]["secret_masked"]

    resp = client.post(
        f"/api/proposals/{proposal['id']}/approve",
        json={"expected_hash": proposal["content_hash"]},
    )
    assert resp.status_code == 200, resp.text
    approved = resp.json()["proposal"]
    assert approved["status"] == "approved"

    entry = client.get("/api/vault/entries", params={"kind": "api_key"}).json()["entries"][0]
    assert entry["id"] == approved["target_id"]
    assert entry["source"] == "agent"
    assert entry["site"] == "northstar.example"
    assert "secret" not in entry
    revealed = client.post(f"/api/vault/entries/{entry['id']}/reveal", json={"confirm": True}).json()
    assert revealed["entry"]["secret"] == secret


def test_credential_proposal_secret_reveal(client: TestClient, store: HostStateStore) -> None:
    """审核弹窗的「显示密钥」：必须二次确认，返回明文但不进列表。"""
    secret = "{{SECRET_q4w8z1tn}}"
    proposal = store.create_proposal(
        kind="credential",
        title="登录密码",
        site="studio-atlas.example",
        summary="测试账号",
        payload={"site": "studio-atlas.example", "kind": "account", "label": "测试账号", "account": "qa@x.test"},
        secret=secret,
    )
    url = f"/api/proposals/{proposal['id']}/reveal"

    assert client.post(url, json={"confirm": False}).status_code == 400
    assert secret not in str(client.get("/api/proposals").json())

    resp = client.post(url, json={"confirm": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["secret"] == secret

    doc = store.create_proposal(
        kind="document", title="doc", site="x.example", summary="", payload={"body_md": "# x"}
    )
    assert client.post(f"/api/proposals/{doc['id']}/reveal", json={"confirm": True}).status_code == 400


def test_proposal_reject_and_counts(client: TestClient, store: HostStateStore) -> None:
    proposal = store.create_proposal(
        kind="document",
        title="待驳回",
        site="northstar.example",
        summary="",
        payload={"title": "待驳回", "body_md": "# x"},
    )
    assert client.get("/api/proposals/count").json()["pending"] == 1
    rejected = client.post(f"/api/proposals/{proposal['id']}/reject", json={"note": "信息不足"}).json()
    assert rejected["proposal"]["status"] == "rejected"
    assert rejected["proposal"]["review_note"] == "信息不足"
    assert client.get("/api/proposals/count").json()["pending"] == 0
    assert client.get("/api/proposals", params={"status": "rejected"}).json()["count"] == 1
    assert client.get("/api/proposals", params={"status": "bogus"}).status_code == 400
    assert client.get("/api/documents").json()["documents"] == []


def test_overview_counts(client: TestClient, store: HostStateStore) -> None:
    _create_vault_entry(client)
    store.create_document(site="northstar.example", title="文档", body_md="正文")
    store.create_proposal(
        kind="document",
        title="待审",
        site="northstar.example",
        summary="",
        payload={"title": "待审", "body_md": ""},
    )
    data = client.get("/api/overview").json()
    assert data["vault_entries"] == 1
    assert data["vault_sites"] == 1
    assert data["documents"] == 1
    assert data["pending_approvals"] == 1
    assert data["runs_total"] == 0
    assert data["runs_active"] == 0
    assert isinstance(data["generated_at"], float)
    assert "app_version" in data


def test_same_run_pending_proposals_dedupe_and_support_replace_proposal_id(
    client: TestClient, store: HostStateStore
) -> None:
    # Two distinct keys for the SAME site, kind, and service account MUST NOT overwrite each other.
    p_ro = store.create_proposal(
        kind="credential",
        title="acme.example · 只读密钥",
        site="acme.example",
        summary="api_key 凭据待审核：svc@acme.example",
        payload={
            "site": "acme.example",
            "kind": "api_key",
            "label": "只读密钥",
            "account": "svc@acme.example",
            "note": "只读权限",
        },
        secret="sk_live_readonly_111111",
        run_id="run_aws_1",
    )
    p_billing = store.create_proposal(
        kind="credential",
        title="acme.example · 账单密钥",
        site="acme.example",
        summary="api_key 凭据待审核：svc@acme.example",
        payload={
            "site": "acme.example",
            "kind": "api_key",
            "label": "账单密钥",
            "account": "svc@acme.example",
            "note": "账单权限",
        },
        secret="sk_live_billing_222222",
        run_id="run_aws_1",
    )
    assert p_ro["id"] != p_billing["id"]
    assert not p_ro.get("replaced")
    assert not p_billing.get("replaced")
    assert len(store.list_proposals("pending")) == 2
    assert store.reveal_proposal_secret(p_ro["id"])["secret"] == "sk_live_readonly_111111"
    assert store.reveal_proposal_secret(p_billing["id"])["secret"] == "sk_live_billing_222222"

    # Exact identical duplicate submission in the same run auto-dedupes and preserves content_hash.
    p_ro_dup = store.create_proposal(
        kind="credential",
        title="acme.example · 只读密钥",
        site="acme.example",
        summary="api_key 凭据待审核：svc@acme.example",
        payload={
            "site": "acme.example",
            "kind": "api_key",
            "label": "只读密钥",
            "account": "svc@acme.example",
            "note": "只读权限",
        },
        secret="sk_live_readonly_111111",
        run_id="run_aws_1",
    )
    assert p_ro_dup["id"] == p_ro["id"]
    assert p_ro_dup.get("replaced") is True
    assert p_ro_dup["content_hash"] == p_ro["content_hash"]
    assert len(store.list_proposals("pending")) == 2

    # Replacing/correcting an existing pending credential requires explicit `replace_proposal_id`.
    p_fixed = store.create_proposal(
        kind="credential",
        title="acme.example · 只读密钥 (已修正)",
        site="acme.example",
        summary="api_key 凭据待审核：svc-fixed@acme.example",
        payload={
            "site": "acme.example",
            "kind": "api_key",
            "label": "只读密钥 (已修正)",
            "account": "svc-fixed@acme.example",
            "note": "修正后的真实密钥",
        },
        secret="sk_live_readonly_fixed_999",
        run_id="run_aws_1",
        replace_proposal_id=p_ro["id"],
    )
    assert p_fixed["id"] == p_ro["id"]
    assert p_fixed.get("replaced") is True
    assert p_fixed["content_hash"] != p_ro["content_hash"]
    assert p_fixed["payload"]["account"] == "svc-fixed@acme.example"
    assert store.reveal_proposal_secret(p_ro["id"])["secret"] == "sk_live_readonly_fixed_999"
    assert len(store.list_proposals("pending")) == 2

    # Cross-run replace_proposal_id is refused.
    with pytest.raises(ValueError, match="当前会话"):
        store.create_proposal(
            kind="credential",
            title="acme.example · 越权替换",
            site="acme.example",
            summary="api_key",
            payload={"site": "acme.example", "kind": "api_key", "label": "越权", "account": "evil@x.test"},
            secret="EvilPass1!@#",
            run_id="run_other",
            replace_proposal_id=p_ro["id"],
        )

    # Document proposals: independent versions (v1 vs v2) and docs referencing an older proposal ID
    # MUST NOT overwrite each other; only exact identical content auto-dedupes, and explicit
    # `replace_proposal_id` performs an intentional in-place revision.
    d1 = store.create_proposal(
        kind="document",
        title="Hoonify 发布说明（v1）",
        site="hoonify.com",
        summary="v1 摘要",
        payload={"site": "hoonify.com", "title": "Hoonify 发布说明（v1）", "body_md": "## 结论\n\nv1 正文"},
        run_id="run_doc_1",
    )
    d2 = store.create_proposal(
        kind="document",
        title="Hoonify 发布说明（v2）",
        site="hoonify.com",
        summary="v2 摘要",
        payload={"site": "hoonify.com", "title": "Hoonify 发布说明（v2）", "body_md": "## 结论\n\nv2 正文"},
        run_id="run_doc_1",
    )
    d_checklist = store.create_proposal(
        kind="document",
        title="Hoonify 验收清单",
        site="hoonify.com",
        summary=f"对照 {d1['id']} 逐项复核",
        payload={
            "site": "hoonify.com",
            "title": "Hoonify 验收清单",
            "body_md": f"## 验收项\n\n基于原手册 {d1['id']} 执行独立验收。",
        },
        run_id="run_doc_1",
    )
    assert len({d1["id"], d2["id"], d_checklist["id"]}) == 3
    assert store.get_proposal(d1["id"])["payload"]["body_md"] == "## 结论\n\nv1 正文"

    # Exact identical duplicate submission in the same run collapses into the existing pending proposal.
    d1_dup = store.create_proposal(
        kind="document",
        title="Hoonify 发布说明（v1）",
        site="hoonify.com",
        summary="v1 摘要",
        payload={"site": "hoonify.com", "title": "Hoonify 发布说明（v1）", "body_md": "## 结论\n\nv1 正文"},
        run_id="run_doc_1",
    )
    assert d1_dup["id"] == d1["id"]
    assert d1_dup.get("replaced") is True

    # Explicit `replace_proposal_id` intentionally revises the targeted document in-place.
    d1_revised = store.create_proposal(
        kind="document",
        title="Hoonify 发布说明（v1.1 修订）",
        site="hoonify.com",
        summary="v1.1 修订摘要",
        payload={"site": "hoonify.com", "title": "Hoonify 发布说明（v1.1 修订）", "body_md": "## 结论\n\nv1.1 修订正文"},
        run_id="run_doc_1",
        replace_proposal_id=d1["id"],
    )
    assert d1_revised["id"] == d1["id"]
    assert d1_revised.get("replaced") is True
    assert store.get_proposal(d1["id"])["payload"]["body_md"] == "## 结论\n\nv1.1 修订正文"
    doc_pendings = [p for p in store.list_proposals("pending") if p["kind"] == "document"]
    assert len(doc_pendings) == 3


async def test_vault_propose_credential_rejects_placeholders_and_serializes_in_dag(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.tool_dag import build_dag

    store = HostStateStore(tmp_path)
    orc = AgentOrchestrator(
        store=store,
        docker_mgr=None,  # type: ignore[arg-type]
        mail_gw=None,  # type: ignore[arg-type]
        llm_gw=None,  # type: ignore[arg-type]
        event_broadcaster=lambda *_: None,
    )
    run = ActiveRunState(run_id="run_guard", title="AWS 注册测试", provider_id="p1")

    for bad_secret in (
        "",
        "{{vault:redacted}}",
        "{{vault:vault_abc123}}",
        "[SECRET_E]",
        "[KEY_A]",
        "Bearer [TOKEN_A]",
        "<密码>",
        "******",
        "C4;h9R...C#12",
        "TODO",
    ):
        res = await orc._execute_tool(
            run,
            "vault_propose_credential",
            {
                "site": "aws.amazon.com",
                "kind": "account",
                "label": "AWS 根用户",
                "account": "qa@icloud.com",
                "secret": bad_secret,
            },
        )
        assert res.get("ok") is False, (bad_secret, res)
    assert store.list_proposals("pending") == []

    # Valid submission followed by exact duplicate auto-dedupes; explicit replace_proposal_id updates in-place;
    # a distinct second key for the same account stays independent.
    r1 = await orc._execute_tool(
        run,
        "vault_propose_credential",
        {
            "site": "https://aws.amazon.com/console",
            "kind": "account",
            "label": "AWS 根用户 (旧)",
            "account": "qa@icloud.com",
            "secret": "FirstValidPass9!@#",
        },
    )
    r1_dup = await orc._execute_tool(
        run,
        "vault_propose_credential",
        {
            "site": "aws.amazon.com",
            "kind": "account",
            "label": "AWS 根用户 (旧)",
            "account": "qa@icloud.com",
            "secret": "FirstValidPass9!@#",
        },
    )
    r2 = await orc._execute_tool(
        run,
        "vault_propose_credential",
        {
            "site": "aws.amazon.com",
            "kind": "account",
            "label": "AWS 根用户 jinghong-qa-0147",
            "account": "qa@icloud.com",
            "secret": "C4;h9R!x2K#m8P",
            "replace_proposal_id": r1["proposal_id"],
        },
    )
    r3 = await orc._execute_tool(
        run,
        "vault_propose_credential",
        {
            "site": "aws.amazon.com",
            "kind": "account",
            "label": "AWS 备用密钥",
            "account": "qa@icloud.com",
            "secret": "SecondDistinctPass8!@#",
        },
    )
    assert r1["ok"] is True and r1_dup["ok"] is True and r2["ok"] is True and r3["ok"] is True
    assert r1["proposal_id"] == r1_dup["proposal_id"] == r2["proposal_id"]
    assert r1_dup["replaced"] is True and r2["replaced"] is True
    assert r3["proposal_id"] != r1["proposal_id"]
    assert len(store.list_proposals("pending")) == 2

    # Two proposal calls for the same site in the same turn serialize via `ordered_after`
    # without inheriting failure cancellation through `depends_on`.
    nodes = build_dag(
        [
            SimpleNamespace(id="c1", name="vault_propose_credential", arguments={"site": "aws.amazon.com", "account": "a"}),
            SimpleNamespace(id="c2", name="vault_propose_credential", arguments={"site": "aws.amazon.com", "account": "a"}),
        ]
    )
    assert "c1" in nodes[1].ordered_after
    assert "c1" not in nodes[1].depends_on


async def test_failed_credential_proposal_never_persists_plaintext_secret(tmp_path: Path) -> None:
    import json
    import sqlite3
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall

    synth_secret = "FailedPropSecret!#9981"
    raw_truncated_secret = "TruncatedRawSecret!#7742"
    store = HostStateStore(tmp_path)
    prov = store.upsert_provider(
        name="TestLLM",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="test-model",
        api_key="sk-test",
    )

    step = 0

    class _FakeLLM:
        async def stream_complete(self, *_a, **_k) -> NormalizedLLMResponse:
            nonlocal step
            step += 1
            if step == 1:
                return NormalizedLLMResponse(
                    content=f"尝试提交凭据 {synth_secret}",
                    reasoning=f"核对密码 {synth_secret}",
                    tool_calls=[
                        NormalizedToolCall(
                            id="tc_fail_missing_acc",
                            name="vault_propose_credential",
                            arguments={
                                "site": "aws.amazon.com",
                                "kind": "account",
                                "label": "AWS 根用户",
                                "account": "",  # missing account -> proposal fails
                                "secret": synth_secret,
                            },
                        ),
                        NormalizedToolCall(
                            id="tc_fail_raw",
                            name="vault_propose_credential",
                            arguments={"_raw": f'{{"site":"aws.amazon.com","secret":"{raw_truncated_secret}'},
                        ),
                    ],
                )
            return NormalizedLLMResponse(content="done", tool_calls=[])

    orc = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_FakeLLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda *_: None,
    )
    run = ActiveRunState(
        run_id="run_secret_leak_check",
        title="Failed Proposal Redaction",
        provider_id=prov["id"],
        messages=[{"role": "user", "content": "save credential"}],
    )
    orc.active_runs[run.run_id] = run
    await orc._agent_loop(run, max_steps=3)
    await orc._flush_persist(run, timeout=5.0)

    # Neither in-memory history nor persisted SQLite columns may contain the plaintext secret.
    assert synth_secret not in json.dumps(run.messages, ensure_ascii=False)
    assert synth_secret not in json.dumps(run.events, ensure_ascii=False)
    assert raw_truncated_secret not in json.dumps(run.messages, ensure_ascii=False)
    assert raw_truncated_secret not in json.dumps(run.events, ensure_ascii=False)

    with sqlite3.connect(store.db_path) as conn:
        row = conn.execute(
            "SELECT messages_json, events_json FROM agent_runs WHERE id = ?",
            (run.run_id,),
        ).fetchone()
    assert row is not None
    assert synth_secret not in row[0]
    assert synth_secret not in row[1]
    assert raw_truncated_secret not in row[0]
    assert raw_truncated_secret not in row[1]
    assert "{{vault:redacted}}" in row[0]


def test_get_run_redacts_legacy_proposal_secret_even_when_vault_empty(
    client: TestClient, store: HostStateStore
) -> None:
    legacy_secret = "LegacyUnsavedCred!4411"
    store.save_agent_run(
        "run_legacy_empty_vault",
        title="Legacy Failed Proposal",
        provider_id="p1",
        status="completed",
        messages=[
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "name": "vault_propose_credential",
                        "arguments": {"site": "example.com", "secret": legacy_secret},
                    }
                ],
            }
        ],
        events=[{"kind": "tool_start", "tool": "vault_propose_credential", "arguments": {"secret": legacy_secret}}],
    )
    resp = client.get("/api/agent/runs/run_legacy_empty_vault")
    assert resp.status_code == 200
    assert legacy_secret not in resp.text
    assert "{{vault:redacted}}" in resp.text


def test_get_vault_entry_by_id_tracks_site_migration_and_returns_404_when_deleted(
    client: TestClient, store: HostStateStore
) -> None:
    created = client.post(
        "/api/vault/entries",
        json={
            "site": "old.example.com",
            "kind": "api_key",
            "label": "可迁移密钥",
            "account": "svc@example.com",
            "secret": "sk-migrate-secret-9988",
        },
    )
    assert created.status_code == 200
    entry_id = created.json()["entry"]["id"]

    # Migrate the entry to a new site; lookup by ID still locates it at its new site without revealing secret.
    patched = client.patch(f"/api/vault/entries/{entry_id}", json={"site": "new.example.com"})
    assert patched.status_code == 200

    fetched = client.get(f"/api/vault/entries/{entry_id}")
    assert fetched.status_code == 200
    entry = fetched.json()["entry"]
    assert entry["id"] == entry_id
    assert entry["site"] == "new.example.com"
    assert "secret" not in entry
    assert "sk-migrate-secret-9988" not in fetched.text

    # Deleted entry returns 404 so the UI can show a clear deleted-entry message.
    assert client.delete(f"/api/vault/entries/{entry_id}").status_code == 200
    missing = client.get(f"/api/vault/entries/{entry_id}")
    assert missing.status_code == 404

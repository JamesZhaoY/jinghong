"""Tests for Account Asset Ledger correlation, custom template export, security, and HTTP routes."""

from __future__ import annotations

import base64
import csv
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from host.asset_ledger import (
    ALLOWED_EXPORT_FIELDS,
    DEFAULT_EXPORT_TEMPLATES,
    list_ledger_assets,
    list_ledger_sites,
    neutralize_csv_cell,
    normalize_ledger_site,
    render_ledger_export,
    template_uses_secrets,
    validate_export_template,
)
from host.auth import AuthManager
from host.routes.asset_ledger import build_asset_ledger_router
from host.state_db import HostStateStore
from host.totp import generate_totp

RFC6238_SEED_SHA1 = base64.b32encode(b"12345678901234567890").decode("ascii")


def _seed_mail_account(
    store: HostStateStore,
    email: str,
    *,
    kind: str = "icloud_imap",
    source: str = "icloud",
    status: str = "ready",
    label: str = "主力邮箱",
) -> None:
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO mail_accounts
                (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
            VALUES (?, ?, ?, '', ?, ?, '', 1, ?)
            """,
            (email.lower(), source, kind, label, status, now),
        )


def _seed_site_usage(
    store: HostStateStore,
    *,
    usage_id: str,
    email: str,
    site_key: str,
    status: str = "registered",
    run_id: str | None = None,
    browser_id: str | None = None,
    note: str = "",
) -> None:
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_site_usages
                (id, email, site_key, purpose, status, run_id, browser_id, lease_id, note, evidence, registered_at, created_at, updated_at)
            VALUES (?, ?, ?, 'register', ?, ?, ?, NULL, ?, '', ?, ?, ?)
            """,
            (
                usage_id,
                email.lower(),
                site_key,
                status,
                run_id,
                browser_id,
                note,
                now if status == "registered" else None,
                now,
                now,
            ),
        )


def _make_ledger_test_app(store: HostStateStore, auth: AuthManager) -> FastAPI:
    app = FastAPI()
    ctx = SimpleNamespace(store=store, auth=auth)
    app.include_router(build_asset_ledger_router(ctx))  # type: ignore[arg-type]
    return app


# ---------------------------------------------------------------------------
# 1. Cross-table correlation & zero-secret exposure in ledger listing
# ---------------------------------------------------------------------------
def test_cross_table_correlation_groups_vault_mail_profile_and_run_without_secrets(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    pwd_secret = "Sup3rS3cret!Pass#9988"
    tok_secret = "ghp_TokenSecretValue1234567890"
    api_secret = "sk-live-ApiKeySecret987654321"
    totp_secret = RFC6238_SEED_SHA1

    # Multiple vault entries for the same (site, email) with variant URLs & email casing
    v_pwd = store.create_vault_entry(
        site="https://www.GitHub.com/login",
        kind="account",
        label="GitHub Main",
        account="Alice@iCloud.com",
        secret=pwd_secret,
        note="Primary dev account",
        status="active",
    )
    v_tok = store.create_vault_entry(
        site="github.com",
        kind="token",
        label="GitHub PAT",
        account="alice@icloud.com",
        secret=tok_secret,
        status="active",
    )
    v_api = store.create_vault_entry(
        site="www.github.com",
        kind="api_key",
        label="GitHub API Key",
        account="alice@icloud.com",
        secret=api_secret,
        status="active",
    )
    v_totp = store.create_vault_entry(
        site="github.com",
        kind="totp",
        label="GitHub 2FA",
        account="alice@icloud.com",
        secret=totp_secret,
        status="active",
    )

    # Unrelated second account on another site
    store.create_vault_entry(
        site="openai.com",
        kind="account",
        label="OpenAI Bob",
        account="bob@outlook.com",
        secret="BobPass!456",
        status="review",
    )

    # Mail account + tags + mail_site_usages
    _seed_mail_account(store, "alice@icloud.com", kind="icloud_imap", status="ready")
    tag_vip = store.create_mail_tag("VIP", color="emerald")
    tag_dev = store.create_mail_tag("Dev", color="blue")
    store.set_mail_account_tags("alice@icloud.com", [tag_vip["id"], tag_dev["id"]])

    # Source agent run
    store.save_agent_run(
        "run_gh_01",
        title="Register GitHub account for Alice",
        provider_id="",
        status="completed",
        messages=[],
        events=[],
    )
    _seed_site_usage(
        store,
        usage_id="msu_01",
        email="alice@icloud.com",
        site_key="github.com",
        status="registered",
        run_id="run_gh_01",
        note="Verified via email code",
    )

    # Browser profile matching via site + notes containing email
    prof = store.upsert_browser_profile(
        name="GitHub Alice Mac",
        site="www.github.com",
        proxy_region="us",
        notes="Bound to alice@icloud.com",
        storage_state={"cookies": [{"name": "sid", "value": "x"}], "origins": []},
    )

    res = list_ledger_assets(store)
    assert res["total"] == 2
    by_key = {a["asset_key"]: a for a in res["assets"]}
    assert "github.com::alice@icloud.com" in by_key
    assert "openai.com::bob@outlook.com" in by_key

    gh = by_key["github.com::alice@icloud.com"]
    assert gh["site"] == "github.com"
    assert gh["email"] == "alice@icloud.com"
    assert gh["username"] == "alice"
    assert gh["status"] == "active"
    assert gh["has_password"] is True
    assert gh["has_token"] is True
    assert gh["has_api_key"] is True
    assert gh["has_totp"] is True
    assert gh["has_bank_card"] is False
    assert gh["totp_entry_id"] == v_totp["id"]
    assert set(gh["vault_entry_ids"]) == {v_pwd["id"], v_tok["id"], v_api["id"], v_totp["id"]}

    assert gh["mail_info"] is not None
    assert gh["mail_info"]["kind"] == "icloud_imap"
    assert gh["mail_info"]["mail_status"] == "ready"
    assert gh["mail_info"]["usage_status"] == "registered"
    assert set(gh["mail_info"]["tags"]) == {"VIP", "Dev"}
    assert set(gh["tags"]) == {"VIP", "Dev"}

    assert gh["profile_info"] is not None
    assert gh["profile_info"]["id"] == prof["id"]
    assert gh["profile_info"]["name"] == "GitHub Alice Mac"
    assert gh["profile_info"]["cookie_count"] == 1

    assert gh["run_id"] == "run_gh_01"
    assert "Register GitHub" in gh["run_title"]

    # Ensure raw secrets NEVER appear anywhere in list_ledger_assets output
    serialized = json.dumps(res, ensure_ascii=False)
    for raw_secret in (pwd_secret, tok_secret, api_secret, totp_secret, "BobPass!456"):
        assert raw_secret not in serialized

    # Filters: site, has_profile, has_totp, status, query
    assert list_ledger_assets(store, has_profile=True)["total"] == 1
    assert list_ledger_assets(store, has_profile=False)["total"] == 1
    assert list_ledger_assets(store, has_totp=True)["total"] == 1
    assert list_ledger_assets(store, site="www.github.com")["total"] == 1
    assert list_ledger_assets(store, status="registered")["total"] == 1
    assert list_ledger_assets(store, status="review")["total"] == 1
    assert list_ledger_assets(store, query="GitHub Alice Mac")["total"] == 1

    # Site rollup counts
    sites = {s["site"]: s for s in list_ledger_sites(store)}
    assert set(sites) == {"github.com", "openai.com"}
    assert sites["github.com"]["accounts_count"] == 1
    assert sites["github.com"]["vault_count"] == 4
    assert sites["github.com"]["mail_count"] == 1
    assert sites["github.com"]["profile_count"] == 1
    assert sites["openai.com"]["accounts_count"] == 1
    assert sites["openai.com"]["profile_count"] == 0

    store.reset_connections()


def test_browser_profile_extended_columns_correlation(tmp_path: Path) -> None:
    """Safely handles extended browser_profiles columns (mail_email, vault_entry_id) when present."""
    store = HostStateStore(data_dir=tmp_path)
    v = store.create_vault_entry(
        site="gitlab.com",
        kind="account",
        label="GitLab User",
        account="carol@example.com",
        secret="CarolSecret123!",
    )
    prof = store.upsert_browser_profile(name="Opaque Profile Name", site="gitlab.com", notes="")

    # Ensure extended browser_profiles columns exist (already migrated via ensure_browser_profiles_extra_schema)
    with store._lock, store._connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(browser_profiles)").fetchall()}
        if "mail_email" not in cols:
            conn.execute("ALTER TABLE browser_profiles ADD COLUMN mail_email TEXT NOT NULL DEFAULT ''")
        if "vault_entry_id" not in cols:
            conn.execute("ALTER TABLE browser_profiles ADD COLUMN vault_entry_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE browser_profiles SET mail_email = ?, vault_entry_id = ? WHERE id = ?",
            ("carol@example.com", v["id"], prof["id"]),
        )

    res = list_ledger_assets(store, site="gitlab.com")
    assert res["total"] == 1
    asset = res["assets"][0]
    assert asset["profile_info"] is not None
    assert asset["profile_info"]["id"] == prof["id"]
    assert asset["profile_info"]["name"] == "Opaque Profile Name"
    store.reset_connections()


# ---------------------------------------------------------------------------
# 2. Template validation, secret detection, CSV formula neutralization
# ---------------------------------------------------------------------------
def test_template_validation_and_secret_detection() -> None:
    assert validate_export_template("{{email}}----{{password}}") == ["email", "password"]
    assert validate_export_template("{{site}}\t{{email}}\t{{email}}\t{{totp_code}}") == [
        "site",
        "email",
        "totp_code",
    ]
    assert template_uses_secrets(["site", "email", "status", "profile_name", "tags"]) is False
    for sec_field in ("password", "token", "api_key", "secret", "totp_secret", "totp_code"):
        assert template_uses_secrets(["email", sec_field]) is True

    # Invalid templates must raise ValueError
    invalid_cases = [
        "",
        "   ",
        "no_placeholders_here",
        "{{unknown_field}}",
        "{{email}}----{{__class__}}",
        "{{{email}}}",
        "{{email}}}",
        "{{email}",
        "{email}",
        "{{email{{site}}}}",
        "{{}}",
        "{{email}}\n{{password}}",
        "{{email}}" + ("-" * 500),  # > 500 chars
    ]
    for bad in invalid_cases:
        with pytest.raises(ValueError):
            validate_export_template(bad)

    # Site normalization consistency
    assert normalize_ledger_site("https://www.GitHub.com/login") == "github.com"
    assert normalize_ledger_site("www.example.co.uk") == "example.co.uk"
    assert normalize_ledger_site("api.example.com:443") == "api.example.com"


def test_csv_formula_injection_neutralization_and_single_pass_rendering(tmp_path: Path) -> None:
    assert neutralize_csv_cell("=HYPERLINK(\"http://evil\")") == "'=HYPERLINK(\"http://evil\")"
    assert neutralize_csv_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert neutralize_csv_cell("-1+1") == "'-1+1"
    assert neutralize_csv_cell("@SUM(A1:A2)") == "'@SUM(A1:A2)"
    assert neutralize_csv_cell("\t=1+1") == "'\t=1+1"
    assert neutralize_csv_cell("\r=2+2") == "'\r=2+2"
    assert neutralize_csv_cell("  =3+3") == "'  =3+3"
    assert neutralize_csv_cell("alice@icloud.com") == "alice@icloud.com"

    store = HostStateStore(data_dir=tmp_path)
    store.create_vault_entry(
        site="example.com",
        kind="account",
        label="Injection Test",
        account="alice@example.com",
        secret="=SUM(A1:A2)",
        note="+1+1 and literal {{password}} marker",
    )

    # CSV neutralizes formula triggers in both non-secret and secret cells
    csv_out = render_ledger_export(
        store,
        template="{{email}},{{password}},{{notes}}",
        output_format="csv",
        mask_secrets=False,
        include_header=True,
    )
    rows = list(csv.reader(io.StringIO(csv_out["content"])))
    assert rows[0] == ["email", "password", "notes"]
    assert rows[1][0] == "alice@example.com"
    assert rows[1][1] == "'=SUM(A1:A2)"
    assert rows[1][2] == "'+1+1 and literal {{password}} marker"

    # Single-pass text rendering does NOT recursively expand {{password}} inside notes!
    txt_out = render_ledger_export(
        store,
        template="{{notes}} || {{email}}",
        output_format="text",
        mask_secrets=False,
    )
    assert txt_out["content"] == "+1+1 and literal {{password}} marker || alice@example.com"
    assert "=SUM(A1:A2)" not in txt_out["content"]

    # JSONL keeps exact raw values without CSV quote prefix
    jsonl_out = render_ledger_export(
        store,
        template="{{email}},{{password}}",
        output_format="jsonl",
        mask_secrets=False,
    )
    parsed = json.loads(jsonl_out["content"])
    assert parsed == {"email": "alice@example.com", "password": "=SUM(A1:A2)"}

    store.reset_connections()


# ---------------------------------------------------------------------------
# 3. Masked preview never decrypts secrets & live TOTP rendering
# ---------------------------------------------------------------------------
def test_masked_preview_never_decrypts_and_live_totp_code_renders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = HostStateStore(data_dir=tmp_path)
    pwd = "PlainTextPassword!777"
    tok = "tok_PlainSecretToken!888"
    store.create_vault_entry(
        site="github.com",
        kind="account",
        label="GH Pass",
        account="totpuser@example.com",
        secret=pwd,
    )
    store.create_vault_entry(
        site="github.com",
        kind="token",
        label="GH Token",
        account="totpuser@example.com",
        secret=tok,
    )
    store.create_vault_entry(
        site="github.com",
        kind="totp",
        label="GH TOTP",
        account="totpuser@example.com",
        secret=RFC6238_SEED_SHA1,
    )

    # Guarantee decrypt_secret is NEVER called during masked preview
    def _forbid_decrypt(_token: str) -> str:
        raise AssertionError("decrypt_secret must NOT be called when mask_secrets=True")

    monkeypatch.setattr(store, "decrypt_secret", _forbid_decrypt)
    preview = render_ledger_export(
        store,
        template="{{email}}----{{password}}----{{token}}----{{totp_secret}}----{{totp_code}}",
        output_format="text",
        mask_secrets=True,
    )
    assert preview["masked"] is True
    assert preview["count"] == 1
    assert preview["content"] == "totpuser@example.com----••••••••----••••••••----••••••••----••••••"
    for secret_val in (pwd, tok, RFC6238_SEED_SHA1):
        assert secret_val not in preview["content"]

    # Restore decrypt_secret and test live TOTP rendering at a deterministic timestamp
    monkeypatch.undo()
    fixed_ts = 1234567890.0
    expected_code = generate_totp(RFC6238_SEED_SHA1, now=fixed_ts)["code"]
    monkeypatch.setattr("host.asset_ledger.time.time", lambda: fixed_ts)

    exported = render_ledger_export(
        store,
        template="{{email}}\t{{password}}\t{{totp_code}}\t{{totp_secret}}",
        output_format="text",
        mask_secrets=False,
    )
    assert exported["count"] == 1
    assert exported["content"] == f"totpuser@example.com\t{pwd}\t{expected_code}\t{RFC6238_SEED_SHA1}"
    store.reset_connections()


# ---------------------------------------------------------------------------
# 4. HTTP Router: auth re-verification, Cache-Control: no-store, audit hygiene
# ---------------------------------------------------------------------------
def test_router_secret_export_requires_admin_password_and_logs_safe_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure auth is NOT disabled so admin password re-verification is enforced
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    store = HostStateStore(data_dir=tmp_path)
    auth = AuthManager(store)
    admin_password = "AdminMasterPassword#2027"
    auth.set_account("admin", admin_password)

    vault_pwd = "VaultSuperSecretPass#42"
    vault_tok = "tok_SuperSecretToken#99"
    store.create_vault_entry(
        site="github.com",
        kind="account",
        label="GH Main",
        account="sec@example.com",
        secret=vault_pwd,
    )
    store.create_vault_entry(
        site="github.com",
        kind="token",
        label="GH Token",
        account="sec@example.com",
        secret=vault_tok,
    )

    app = _make_ledger_test_app(store, auth)
    client = TestClient(app)

    # 1. GET /api/ledger/sites & GET /api/ledger/assets
    sites_resp = client.get("/api/ledger/sites")
    assert sites_resp.status_code == 200
    assert "no-store" in sites_resp.headers["cache-control"]
    assert sites_resp.json()["sites"][0]["site"] == "github.com"

    assets_resp = client.get("/api/ledger/assets")
    assert assets_resp.status_code == 200
    assert "no-store" in assets_resp.headers["cache-control"]
    body = assets_resp.json()
    assert body["total"] == 1
    assert body["requires_password_for_secrets"] is True
    assert set(body["allowed_fields"]) == set(ALLOWED_EXPORT_FIELDS)
    assert len(body["templates"]) == len(DEFAULT_EXPORT_TEMPLATES)
    assert vault_pwd not in assets_resp.text
    assert vault_tok not in assets_resp.text

    # 2. Preview works without password and never leaks plaintext
    prev_resp = client.post(
        "/api/ledger/export/preview",
        json={
            "template": "{{email}}----{{password}}----{{token}}",
            "format": "text",
        },
    )
    assert prev_resp.status_code == 200
    assert "no-store" in prev_resp.headers["cache-control"]
    assert prev_resp.json()["content"] == "sec@example.com----••••••••----••••••••"
    assert vault_pwd not in prev_resp.text
    assert vault_tok not in prev_resp.text

    # 3. Non-secret export succeeds without password
    safe_exp = client.post(
        "/api/ledger/export",
        json={
            "site": "github.com",
            "template": "{{site}},{{email}},{{status}}",
            "format": "csv",
            "include_header": True,
        },
    )
    assert safe_exp.status_code == 200
    assert safe_exp.headers["cache-control"] == "no-store, max-age=0"
    assert safe_exp.headers["pragma"] == "no-cache"
    assert "github.com,sec@example.com,active" in safe_exp.json()["content"]

    # 4. Secret export without password -> 403
    no_pw_resp = client.post(
        "/api/ledger/export",
        json={
            "site": "github.com",
            "template": "{{email}}----{{password}}----{{token}}",
            "format": "text",
        },
    )
    assert no_pw_resp.status_code == 403
    assert vault_pwd not in no_pw_resp.text

    # 5. Secret export with wrong password -> 403
    wrong_pw = "DefinitelyWrongPassword!999"
    bad_pw_resp = client.post(
        "/api/ledger/export",
        json={
            "site": "github.com",
            "template": "{{email}}----{{password}}----{{token}}",
            "format": "text",
            "password": wrong_pw,
        },
    )
    assert bad_pw_resp.status_code == 403
    assert vault_pwd not in bad_pw_resp.text

    # 6. Secret export with valid admin password -> 200 + Cache-Control: no-store
    ok_resp = client.post(
        "/api/ledger/export",
        json={
            "site": "github.com",
            "template": "{{email}}----{{password}}----{{token}}",
            "format": "text",
            "password": admin_password,
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.headers["cache-control"] == "no-store, max-age=0"
    assert ok_resp.headers["pragma"] == "no-cache"
    ok_json = ok_resp.json()
    assert ok_json["count"] == 1
    assert ok_json["filename"].endswith(".txt")
    assert ok_json["content"] == f"sec@example.com----{vault_pwd}----{vault_tok}"

    # 7. Invalid template returns 400
    bad_tpl = client.post(
        "/api/ledger/export",
        json={"template": "{{email}}----{{not_allowed}}", "format": "text"},
    )
    assert bad_tpl.status_code == 400

    # 8. Audit log records export metadata and NEVER leaks secrets, content, or passwords
    with store._lock, store._connect() as conn:
        audit_rows = conn.execute(
            "SELECT category, action, detail_json FROM audit_logs WHERE category = 'asset_ledger' ORDER BY id ASC"
        ).fetchall()
    assert len(audit_rows) >= 3
    export_logs = [json.loads(r["detail_json"]) for r in audit_rows if r["action"] == "export"]
    assert any(
        d.get("includes_secrets") is True
        and d.get("count") == 1
        and d.get("fields") == ["email", "password", "token"]
        for d in export_logs
    )
    all_audit_text = json.dumps([dict(r) for r in audit_rows], ensure_ascii=False)
    for forbidden in (vault_pwd, vault_tok, admin_password, wrong_pw):
        assert forbidden not in all_audit_text

    store.reset_connections()


def test_preview_enforces_max_10_rows_and_handles_bank_card_and_proposal_run_link(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    # Create 15 accounts on same site to verify preview caps at 10 rows
    for i in range(15):
        store.create_vault_entry(
            site="shop.example.com",
            kind="account",
            label=f"Shop User {i}",
            account=f"user{i:02d}@example.com",
            secret=f"SecretPwd_{i:02d}!",
        )

    # Add a bank_card entry + approved proposal linking to an agent run for user00
    v_card = store.create_vault_entry(
        site="shop.example.com",
        kind="bank_card",
        label="Corporate Visa",
        account="user00@example.com",
        card_number="4111111111111111",
        card_expiry="08/29",
        card_cvv="123",
    )
    store.save_agent_run(
        "run_prop_99",
        title="Checkout card setup",
        provider_id="",
        status="completed",
        messages=[],
        events=[],
    )
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO approval_proposals
                (id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc, content_hash, status, target_id, review_note, created_at, updated_at)
            VALUES ('prop_1', 'credential', 'Card', 'shop.example.com', '', 'Agent', 'run_prop_99', '{}', '', 'h1', 'approved', ?, '', ?, ?)
            """,
            (v_card["id"], now, now),
        )

    listed = list_ledger_assets(store, site="shop.example.com", query="user00@example.com")
    assert listed["total"] == 1
    u0 = listed["assets"][0]
    assert u0["has_password"] is True
    assert u0["has_bank_card"] is True
    assert u0["run_id"] == "run_prop_99"
    assert u0["run_title"] == "Checkout card setup"

    auth = AuthManager(store)
    app = _make_ledger_test_app(store, auth)
    client = TestClient(app)

    prev = client.post(
        "/api/ledger/export/preview",
        json={"site": "shop.example.com", "template": "{{email}}----{{password}}", "format": "text"},
    )
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["count"] == 10
    assert pdata["total_matched"] == 15
    assert pdata["truncated"] is True
    assert len(pdata["content"].splitlines()) == 10
    assert "SecretPwd_" not in pdata["content"]

    store.reset_connections()


def test_ledger_handles_deleted_run_id_without_500(tmp_path: Path) -> None:
    """Regression: an asset referencing a deleted run_id must NOT raise AttributeError (HTTP 500)."""
    store = HostStateStore(data_dir=tmp_path)
    v = store.create_vault_entry(
        site="deleted-run.example.com",
        kind="account",
        label="Orphaned Run Cred",
        account="orphan@example.com",
        secret="OrphanPass123!",
    )
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO approval_proposals
                (id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc, content_hash, status, target_id, review_note, created_at, updated_at)
            VALUES ('prop_orphan', 'credential', 'Orphan', 'deleted-run.example.com', '', 'Agent', 'run_deleted_999', '{}', '', 'h_orphan', 'approved', ?, '', ?, ?)
            """,
            (v["id"], now, now),
        )

    auth = AuthManager(store)
    app = _make_ledger_test_app(store, auth)
    client = TestClient(app)

    resp_assets = client.get("/api/ledger/assets")
    assert resp_assets.status_code == 200
    body = resp_assets.json()
    assert body["total"] == 1
    assert body["assets"][0]["run_id"] == "run_deleted_999"
    assert body["assets"][0]["run_info"] == {"id": "run_deleted_999", "title": "", "status": ""}

    resp_sites = client.get("/api/ledger/sites")
    assert resp_sites.status_code == 200
    assert len(resp_sites.json()["sites"]) == 1
    store.reset_connections()


def test_ledger_one_click_import_preview_commit_conflicts_and_roundtrip_export(tmp_path: Path) -> None:
    """One-click import supports auto/template/csv/jsonl, masked preview, skip/overwrite, and audit logging."""
    store = HostStateStore(data_dir=tmp_path)
    auth = AuthManager(store)
    app = _make_ledger_test_app(store, auth)
    client = TestClient(app)

    # 1. Masked preview of 4-part template lines (must never leak plaintext secrets)
    raw_lines = (
        "\ufeffalice@example.com----AliceSecret1!----tok_alice_999----JBSWY3DPEHPK3PXP\n"
        "bob@example.com----BobSecret2!----tok_bob_888----INVALID_BASE32***\n"
        "charlie@example.com----CharlieSecret3!\n"
    )
    prev = client.post(
        "/api/ledger/import/preview",
        json={
            "content": raw_lines,
            "format": "template",
            "template": "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
            "default_site": "github.com",
            "on_conflict": "skip",
        },
    )
    assert prev.status_code == 200
    assert "no-store" in prev.headers.get("cache-control", "")
    pdata = prev.json()
    assert pdata["valid_rows"] == 2
    assert pdata["invalid_rows"] == 1
    assert pdata["errors"][0]["line"] == 2
    assert "AliceSecret1!" not in prev.text
    assert "tok_alice_999" not in prev.text
    assert "JBSWY3DPEHPK3PXP" not in prev.text

    # 2. Commit import (valid rows succeed, invalid TOTP row isolated)
    imp = client.post(
        "/api/ledger/import",
        json={
            "content": raw_lines,
            "format": "template",
            "template": "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
            "default_site": "github.com",
            "on_conflict": "skip",
        },
    )
    assert imp.status_code == 200
    idata = imp.json()
    assert idata["rows_imported"] == 2
    assert idata["created_entries"] == 4  # alice (pwd+tok+totp) + charlie (pwd)
    assert idata["failed_rows"] == 1

    # 3. Skip vs Overwrite on re-import
    imp_skip = client.post(
        "/api/ledger/import",
        json={
            "content": "charlie@example.com----CharlieUpdatedPass99!",
            "format": "auto",
            "default_site": "github.com",
            "on_conflict": "skip",
        },
    )
    assert imp_skip.status_code == 200
    assert imp_skip.json()["skipped_entries"] == 1
    assert imp_skip.json()["updated_entries"] == 0

    imp_overwrite = client.post(
        "/api/ledger/import",
        json={
            "content": "site,email,password,notes\ngithub.com,charlie@example.com,CharlieUpdatedPass99!,updated via csv\n",
            "format": "csv",
            "on_conflict": "overwrite",
        },
    )
    assert imp_overwrite.status_code == 200
    assert imp_overwrite.json()["updated_entries"] == 1

    # 4. JSONL import + roundtrip export verifies decrypted values match
    imp_jsonl = client.post(
        "/api/ledger/import",
        json={
            "content": '{"site":"gitlab.com","email":"dana@example.com","password":"DanaPass77!","api_key":"glpat_777"}\n',
            "format": "jsonl",
            "on_conflict": "skip",
        },
    )
    assert imp_jsonl.status_code == 200
    assert imp_jsonl.json()["created_entries"] == 2

    exp = client.post(
        "/api/ledger/export",
        json={
            "site": "github.com",
            "template": "{{email}}----{{password}}",
            "format": "text",
        },
    )
    assert exp.status_code == 200
    assert "alice@example.com----AliceSecret1!" in exp.json()["content"]
    assert "charlie@example.com----CharlieUpdatedPass99!" in exp.json()["content"]

    # 5. Audit log recorded import without leaking secrets
    logs = store.list_audit_logs(category="asset_ledger", limit=20)["logs"]
    import_logs = [row for row in logs if row["action"] == "import"]
    assert len(import_logs) >= 3
    for row in import_logs:
        raw_detail = str(row)
        assert "AliceSecret1!" not in raw_detail
        assert "CharlieUpdatedPass99!" not in raw_detail
        assert "glpat_777" not in raw_detail

    store.reset_connections()

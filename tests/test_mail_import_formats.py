"""Regression tests for Round 3 P2-03: unified mail import format parsing (CSV/TSV/JSON/TXT, BOM, multi-file)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from host.routes.mail import build_mail_router
from host.state_db import HostStateStore


_CID_1 = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"
_CID_2 = "11111111-2222-3333-4444-555555555555"


def _build_mail_test_app(store: HostStateStore) -> TestClient:
    app = FastAPI()

    class _DummyMailGw:
        pass

    app.include_router(build_mail_router(SimpleNamespace(store=store, mail_gw=_DummyMailGw())))
    return TestClient(app)


def test_csv_with_bom_and_standard_headers_imports_all_supported_kinds(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    store.upsert_icloud_master(email="master@icloud.com", app_password="abcd-efgh-ijkl-mnop")

    # 1. Microsoft standard CSV with UTF-8 BOM, quoted token containing comma, and invalid row
    ms_csv = (
        "\ufeffemail,password,client_id,refresh_token,label\r\n"
        f'alice@outlook.com,Pass#1,{_CID_1},"rt_with,comma_1",VIP\r\n'
        f"bob@hotmail.com,Pass#2,{_CID_2},rt_plain_2,\r\n"
        f"missing_token@outlook.com,Pass#3,{_CID_1},,\r\n"
        "not-an-email,Pass#4,cid,rt\r\n"
    )
    res_ms = store.import_mailboxes_bulk(ms_csv)
    assert res_ms["format"] == "csv"
    assert res_ms["imported"] == 2
    assert res_ms["invalid_count"] == 2
    assert res_ms["invalid_lines"] == [4, 5]
    assert res_ms["error"] == ""

    meta_a, cred_a = store.get_mailbox_credential("alice@outlook.com")
    assert meta_a is not None
    assert cred_a["kind"] == "microsoft"
    assert cred_a["client_id"] == _CID_1
    assert cred_a["refresh_token"] == "rt_with,comma_1"
    assert meta_a["label"] == "VIP"

    # Missing-token Microsoft row must NOT silently bind as iCloud alias even though 1 iCloud master exists.
    meta_missing, _ = store.get_mailbox_credential("missing_token@outlook.com")
    assert meta_missing is None

    # 2. Domain JWT CSV: row missing JWT must NOT be misclassified as iCloud pickup URL
    dom_csv = (
        "email,base_url,jwt,site_password,label\n"
        "cf1@example.org,https://mail-api.example.org,eyJhbGciOiJIUzI1NiJ9.payload.sig,sitepwd1,CF One\n"
        "cf_missing_jwt@example.org,https://mail-api.example.org,,sitepwd2,Bad Row\n"
    )
    res_dom = store.import_mailboxes_bulk(dom_csv)
    assert res_dom["format"] == "csv"
    assert res_dom["imported"] == 1
    assert res_dom["invalid_lines"] == [3]
    meta_cf, cred_cf = store.get_mailbox_credential("cf1@example.org")
    assert meta_cf is not None and cred_cf["kind"] == "cf_temp_email_jwt"
    assert cred_cf["jwt"] == "eyJhbGciOiJIUzI1NiJ9.payload.sig"
    assert cred_cf["site_password"] == "sitepwd1"
    assert meta_cf["label"] == "CF One"
    meta_cf_bad, _ = store.get_mailbox_credential("cf_missing_jwt@example.org")
    assert meta_cf_bad is None

    # 3. iCloud pickup URL + iCloud alias bound to master CSV
    icloud_csv = (
        "email,pickup_url\n"
        "pick@icloud.com,https://pickup.example.com/api/pickup/deadbeef\n"
    )
    res_ic = store.import_mailboxes_bulk(icloud_csv)
    assert res_ic["imported"] == 1
    meta_pick, cred_pick = store.get_mailbox_credential("pick@icloud.com")
    assert meta_pick is not None
    assert cred_pick == {"kind": "icloud_pickup", "pickup_url": "https://pickup.example.com/api/pickup/deadbeef"}

    alias_csv = "email,label\nalias1@icloud.com,Shopping\n"
    res_alias = store.import_mailboxes_bulk(alias_csv, icloud_master_email="master@icloud.com")
    assert res_alias["imported"] == 1
    meta_alias, cred_alias = store.get_mailbox_credential("alias1@icloud.com")
    assert meta_alias is not None and cred_alias["kind"] == "icloud_imap"
    assert cred_alias["master_email"] == "master@icloud.com"
    assert meta_alias["label"] == "Shopping"


def test_tsv_and_headerless_csv_and_unrecognized_header_error(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")

    tsv_payload = (
        "\ufeffemail\tclient_id\trefresh_token\n"
        f"tsv1@outlook.com\t{_CID_1}\trt_tsv_1\n"
        "bad_tsv_row\t\t\n"
    )
    res_tsv = store.import_mailboxes_bulk(tsv_payload)
    assert res_tsv["format"] == "tsv"
    assert res_tsv["imported"] == 1
    assert res_tsv["invalid_lines"] == [3]

    # Headerless CSV uploaded as .csv file
    headerless_csv = f"hl1@outlook.com,Pass1,{_CID_2},rt_hl_1\n"
    res_hl = store.import_mailboxes_files([{"filename": "headerless.csv", "content": headerless_csv}])
    assert res_hl["imported"] == 1
    assert res_hl["failed_files"] == []
    assert res_hl["file_results"][0]["format"] == "csv"

    # Unrecognized CSV header fails immediately as ambiguous_header (line 1) without positional fallback
    bogus_csv = "foo,bar\n1,2\n"
    res_bogus = store.import_mailboxes_files([{"filename": "bogus.csv", "content": bogus_csv}])
    assert res_bogus["imported"] == 0
    assert res_bogus["failed_files"] == ["bogus.csv"]
    assert res_bogus["file_results"][0]["error"]
    assert res_bogus["file_results"][0]["invalid_lines"] == [1]


def test_multi_json_and_mixed_format_files_via_api_with_partial_failure_feedback(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    json_file_1 = "\ufeff" + json.dumps(
        [
            {"email": "j1@outlook.com", "client": _CID_1, "refreshToken": "rt_j1"},
            {"email": "bad-json-entry", "client": "", "refreshToken": ""},
        ]
    )
    json_file_2 = json.dumps(
        {
            "accounts": [
                {"email": "j2@outlook.com", "client_id": _CID_2, "refresh_token": "rt_j2", "scope": "Mail.Read"}
            ]
        }
    )
    csv_file = (
        "\ufeffemail,password,client_id,refresh_token\n"
        f"csv_mix@hotmail.com,pw,{_CID_1},rt_csv_mix\n"
        "broken_csv_row,pw,,\n"
    )
    tsv_file = (
        "email\tbase_url\tjwt\n"
        "tsv_mix@dom.example\thttps://worker.dom.example\teyJ.mix.sig\n"
    )
    txt_file = f"\ufefftxt_mix@outlook.com----pw----{_CID_2}----rt_txt_mix\n"
    corrupt_json = "[{\"email\": \"oops@outlook.com\""

    resp = client.post(
        "/api/mail/import",
        json={
            "raw_text": "",
            "default_kind": "auto",
            "icloud_master_email": "",
            "files": [
                {"filename": "part1.json", "content": json_file_1},
                {"filename": "part2.json", "content": json_file_2},
                {"filename": "batch.csv", "content": csv_file},
                {"filename": "domain.tsv", "content": tsv_file},
                {"filename": "plain.txt", "content": txt_file},
                {"filename": "corrupt.json", "content": corrupt_json},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # 1 (part1.json) + 1 (part2.json) + 1 (batch.csv) + 1 (domain.tsv) + 1 (plain.txt) = 5 valid accounts
    assert body["imported"] == 5
    assert body["failed_files"] == ["corrupt.json"]
    # Invalid items: 1 in part1.json + 1 in batch.csv + 1 parse error in corrupt.json = 3
    assert body["invalid_count"] == 3

    by_name = {r["filename"]: r for r in body["file_results"]}
    assert by_name["part1.json"]["format"] == "json"
    assert by_name["part1.json"]["imported"] == 1
    assert by_name["part1.json"]["invalid_lines"] == [2]
    assert by_name["part1.json"]["error"] == ""

    assert by_name["part2.json"]["format"] == "json"
    assert by_name["part2.json"]["imported"] == 1
    assert by_name["part2.json"]["invalid_count"] == 0

    assert by_name["batch.csv"]["format"] == "csv"
    assert by_name["batch.csv"]["imported"] == 1
    assert by_name["batch.csv"]["invalid_lines"] == [3]

    assert by_name["domain.tsv"]["format"] == "tsv"
    assert by_name["domain.tsv"]["imported"] == 1

    assert by_name["plain.txt"]["format"] == "text"
    assert by_name["plain.txt"]["imported"] == 1

    assert by_name["corrupt.json"]["format"] == "json"
    assert by_name["corrupt.json"]["imported"] == 0
    assert "JSON 解析失败" in by_name["corrupt.json"]["error"]

    # Every valid record across all 5 valid files is actually persisted in the vault.
    for addr in (
        "j1@outlook.com",
        "j2@outlook.com",
        "csv_mix@hotmail.com",
        "tsv_mix@dom.example",
        "txt_mix@outlook.com",
    ):
        meta, cred = store.get_mailbox_credential(addr)
        assert meta is not None and cred, f"Expected {addr} to be imported"


def test_import_files_validation_limits_return_400(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    too_many = [{"filename": f"f{i}.txt", "content": "a"} for i in range(51)]
    resp = client.post("/api/mail/import", json={"files": too_many})
    assert resp.status_code == 400


def test_r4_p1_02_ambiguous_csv_header_and_cross_type_conflict_preserve_existing_account(
    tmp_path: Path,
) -> None:
    """Round 4 P1-02: ambiguous CSV headers (e.g. `email,unrecognized_field`), headerless 2-col notes,
    and cross-type updates must NEVER corrupt an existing Microsoft account into iCloud."""
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    # Seed an existing Microsoft account with explicit metadata and credentials
    seed_csv = (
        "email,password,client_id,refresh_token,label\n"
        f"victim@outlook.com,Pass123,{_CID_1},rt_original_secret,Original VIP\n"
    )
    seed_res = store.import_mailboxes_bulk(seed_csv)
    assert seed_res["imported"] == 1

    def _assert_victim_intact() -> None:
        meta, cred = store.get_mailbox_credential("victim@outlook.com")
        assert meta is not None
        assert meta["kind"] == "microsoft"
        assert meta["source"] == "hotmail"
        assert meta["label"] == "Original VIP"
        assert cred["kind"] == "microsoft"
        assert cred["client_id"] == _CID_1
        assert cred["refresh_token"] == "rt_original_secret"
        assert store.list_icloud_masters() == []

    _assert_victim_intact()

    # 1. Ambiguous header `email,unrecognized_field` uploaded as CSV file
    ambiguous_csv = "email,unrecognized_field\nvictim@outlook.com,ordinary_remark\n"
    r1 = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "bad_hdr.csv", "content": ambiguous_csv}]},
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["imported"] == 0
    assert b1["failed_files"] == ["bad_hdr.csv"]
    assert "表头" in b1["file_results"][0]["error"]
    _assert_victim_intact()

    # 2. Same ambiguous header pasted directly into raw_text (without filename)
    r2 = client.post("/api/mail/import", json={"raw_text": ambiguous_csv})
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["imported"] == 0
    assert "表头" in b2["error"]
    _assert_victim_intact()

    # 3. Headerless 2-column CSV with ordinary note must NOT be misparsed as iCloud master+app_password
    r3 = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "two_col.csv", "content": "victim@outlook.com,ordinary_remark\n"}]},
    )
    assert r3.status_code == 200
    assert r3.json()["imported"] == 0
    _assert_victim_intact()

    # 4. Explicit cross-type update (valid iCloud pickup URL for existing Microsoft email) is blocked by default
    cross_csv = "email,pickup_url\nvictim@outlook.com,https://pickup.example.com/api/pickup/deadbeef\n"
    r4 = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "cross.csv", "content": cross_csv}]},
    )
    assert r4.status_code == 200
    b4 = r4.json()
    assert b4["imported"] == 0
    assert b4["conflict_count"] == 1
    assert b4["conflicts"][0]["email"] == "victim@outlook.com"
    assert b4["conflicts"][0]["existing_kind"] == "microsoft"
    assert b4["conflicts"][0]["incoming_kind"] == "icloud_pickup"
    assert b4["file_results"][0]["conflict_count"] == 1
    _assert_victim_intact()

    # 5. Same-type Microsoft refresh-token rotation still succeeds cleanly
    refresh_csv = (
        "email,password,client_id,refresh_token\n"
        f"victim@outlook.com,Pass123,{_CID_1},rt_rotated_ok\n"
    )
    r5 = client.post("/api/mail/import", json={"raw_text": refresh_csv})
    assert r5.status_code == 200
    assert r5.json()["imported"] == 1
    assert r5.json()["conflict_count"] == 0
    meta_after, cred_after = store.get_mailbox_credential("victim@outlook.com")
    assert meta_after is not None and meta_after["label"] == "Original VIP"
    assert cred_after["refresh_token"] == "rt_rotated_ok"

    # 6. Explicit allow_kind_overwrite=True permits intentional migration
    r6 = client.post(
        "/api/mail/import",
        json={"raw_text": cross_csv, "allow_kind_overwrite": True},
    )
    assert r6.status_code == 200
    assert r6.json()["imported"] == 1
    assert r6.json()["conflict_count"] == 0
    meta_mig, cred_mig = store.get_mailbox_credential("victim@outlook.com")
    assert meta_mig is not None and meta_mig["kind"] == "icloud_pickup"
    assert cred_mig["kind"] == "icloud_pickup"


def test_r4_p2_02_malformed_unclosed_quote_and_oversized_csv_isolated_per_file(
    tmp_path: Path,
) -> None:
    """Round 4 P2-02: unclosed quotes must not swallow subsequent rows, oversized fields (>131072 chars)
    must not trigger HTTP 500, partial staged rows/masters from failed files must be discarded, and
    sibling valid files in the same upload must still import cleanly."""
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    # 1. Valid sibling file
    good_csv = (
        "email,password,client_id,refresh_token\n"
        f"good_sibling@outlook.com,pw,{_CID_1},rt_good_sibling\n"
    )
    # 2. Malformed CSV with a valid row (and an iCloud master!) BEFORE an unclosed quote on line 4
    unclosed_csv = (
        "email,master_email,app_password\n"
        "staged_before_fail@icloud.com,staged_master@icloud.com,abcd-efgh-ijkl-mnop\n"
        f"a@outlook.com,pw,{_CID_1}\n"
        'unclosed@outlook.com,staged_master@icloud.com,"unterminated_secret\n'
        "swallowed@icloud.com,staged_master@icloud.com,abcd-efgh-ijkl-mnop\n"
    )
    # 3. Oversized CSV exceeding Python's default 131,072 csv.field_size_limit!
    oversized_csv = (
        "email,password,client_id,refresh_token\n"
        f"huge@outlook.com,pw,{_CID_2}," + ("A" * 150_000) + "\n"
    )
    # 4. Field exceeding our explicit 16,384-char limit (even though < 131,072)
    medium_oversized_csv = (
        "email,password,client_id,refresh_token\n"
        f"medhuge@outlook.com,pw,{_CID_2}," + ("B" * 20_000) + "\n"
    )

    resp = client.post(
        "/api/mail/import",
        json={
            "files": [
                {"filename": "good.csv", "content": good_csv},
                {"filename": "unclosed.csv", "content": unclosed_csv},
                {"filename": "oversized.csv", "content": oversized_csv},
                {"filename": "med_oversized.csv", "content": medium_oversized_csv},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["imported"] == 1
    assert set(body["failed_files"]) == {"unclosed.csv", "oversized.csv", "med_oversized.csv"}

    by_name = {r["filename"]: r for r in body["file_results"]}
    assert by_name["good.csv"]["imported"] == 1
    assert by_name["good.csv"]["error"] == ""

    assert by_name["unclosed.csv"]["imported"] == 0
    assert by_name["unclosed.csv"]["invalid_lines"] == [4]
    assert "引号未闭合" in by_name["unclosed.csv"]["error"]

    assert by_name["oversized.csv"]["imported"] == 0
    assert by_name["oversized.csv"]["invalid_lines"] == [2]
    assert "超长字段" in by_name["oversized.csv"]["error"]

    assert by_name["med_oversized.csv"]["imported"] == 0
    assert by_name["med_oversized.csv"]["invalid_lines"] == [2]
    assert "超长字段" in by_name["med_oversized.csv"]["error"]

    # Sibling valid file imported cleanly
    meta_ok, cred_ok = store.get_mailbox_credential("good_sibling@outlook.com")
    assert meta_ok is not None and cred_ok["refresh_token"] == "rt_good_sibling"

    # Partial staged account AND staged iCloud master from `unclosed.csv` were completely discarded!
    meta_discarded, _ = store.get_mailbox_credential("staged_before_fail@icloud.com")
    assert meta_discarded is None
    assert store.list_icloud_masters() == []

    # Also test single pasted raw_text with unclosed quote and oversized field (never HTTP 500)
    r_single_unclosed = client.post(
        "/api/mail/import",
        json={
            "raw_text": (
                "email,password,client_id,refresh_token\n"
                f'u1@outlook.com,pw,{_CID_1},"rt_unclosed\n'
                f"u2@outlook.com,pw,{_CID_2},rt_next\n"
            )
        },
    )
    assert r_single_unclosed.status_code == 200
    assert r_single_unclosed.json()["imported"] == 0
    assert r_single_unclosed.json()["invalid_lines"] == [2]
    assert "引号未闭合" in r_single_unclosed.json()["error"]

    r_single_huge = client.post("/api/mail/import", json={"raw_text": oversized_csv})
    assert r_single_huge.status_code == 200
    assert r_single_huge.json()["imported"] == 0
    assert "超长字段" in r_single_huge.json()["error"]


def test_r5_p2_01_csv_extra_columns_and_duplicate_canonical_headers_preserve_existing_account(
    tmp_path: Path,
) -> None:
    """Round 5 P2-01: CSV rows with extra non-empty columns beyond header length and headers with
    duplicate canonical aliases (e.g. `refresh_token` + `refreshToken`) must be rejected without
    overwriting existing same-type account credentials."""
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    seed = (
        "email,client_id,refresh_token,label\n"
        f"guard@outlook.com,{_CID_1},rt_original_v1,Original\n"
    )
    assert store.import_mailboxes_bulk(seed)["imported"] == 1

    def _assert_original() -> None:
        meta, cred = store.get_mailbox_credential("guard@outlook.com")
        assert meta is not None and meta["label"] == "Original"
        assert cred["client_id"] == _CID_1
        assert cred["refresh_token"] == "rt_original_v1"

    # 1. 3-column header with 4-column data row (extra non-empty field!)
    extra_col_csv = (
        "email,client_id,refresh_token\n"
        f"guard@outlook.com,{_CID_1},rt_corrupted_shifted,unexpected_extra_col\n"
    )
    r_extra = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "extra_cols.csv", "content": extra_col_csv}]},
    )
    assert r_extra.status_code == 200
    b_extra = r_extra.json()
    assert b_extra["imported"] == 0
    assert b_extra["invalid_count"] == 1
    assert b_extra["file_results"][0]["invalid_lines"] == [2]
    _assert_original()

    # 2. Duplicate canonical headers (`refresh_token` AND `refreshToken` with different values)
    dup_hdr_csv = (
        "email,client_id,refresh_token,refreshToken\n"
        f"guard@outlook.com,{_CID_1},rt_first,rt_second\n"
    )
    r_dup = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "dup_hdr.csv", "content": dup_hdr_csv}]},
    )
    assert r_dup.status_code == 200
    b_dup = r_dup.json()
    assert b_dup["imported"] == 0
    assert b_dup["failed_files"] == ["dup_hdr.csv"]
    assert "重复" in b_dup["file_results"][0]["error"]
    assert "refresh_token" in b_dup["file_results"][0]["error"]
    _assert_original()

    # 3. Duplicate canonical headers pasted directly in raw_text (without filename)
    r_dup_raw = client.post("/api/mail/import", json={"raw_text": dup_hdr_csv})
    assert r_dup_raw.status_code == 200
    assert r_dup_raw.json()["imported"] == 0
    assert "重复" in r_dup_raw.json()["error"]
    _assert_original()

    # 4. Headerless 5-column CSV (extra non-empty 5th column) must also be rejected
    r_hl5 = client.post(
        "/api/mail/import",
        json={
            "files": [
                {
                    "filename": "hl5.csv",
                    "content": f"guard@outlook.com,pw,{_CID_1},rt_shifted,extra5\n",
                }
            ]
        },
    )
    assert r_hl5.status_code == 200
    assert r_hl5.json()["imported"] == 0
    _assert_original()


def test_r5_p2_02_json_preserves_empty_and_null_field_presence_matching_csv_parity(
    tmp_path: Path,
) -> None:
    """Round 5 P2-02: JSON objects containing empty/null `jwt` (or `refresh_token`) MUST be rejected
    identically to CSV/TSV instead of falling back to `icloud_pickup` or bare iCloud alias binding;
    conflicting JSON alias keys must also be rejected."""
    store = HostStateStore(tmp_path / "data")
    store.upsert_icloud_master(email="master@icloud.com", app_password="abcd-efgh-ijkl-mnop")
    client = _build_mail_test_app(store)

    # 1. Domain mail with `base_url` + empty/null `jwt`: CSV, TSV, and JSON must ALL reject!
    csv_missing_jwt = "email,base_url,jwt\ncsv_nojwt@dom.example,https://mail.dom.example,\n"
    tsv_missing_jwt = "email\tbase_url\tjwt\ntsv_nojwt@dom.example\thttps://mail.dom.example\t\n"
    json_missing_jwt = json.dumps(
        [
            {"email": "json_empty_jwt@dom.example", "base_url": "https://mail.dom.example", "jwt": ""},
            {"email": "json_null_jwt@dom.example", "base_url": "https://mail.dom.example", "jwt": None},
        ]
    )

    for label, payload in (
        ("csv", {"raw_text": csv_missing_jwt}),
        ("tsv", {"raw_text": tsv_missing_jwt}),
        ("json", {"raw_text": json_missing_jwt}),
    ):
        resp = client.post("/api/mail/import", json=payload)
        assert resp.status_code == 200, f"{label}: {resp.text}"
        body = resp.json()
        assert body["imported"] == 0, f"{label} should reject missing JWT: {body}"
        assert body["invalid_count"] >= 1

    for addr in ("csv_nojwt@dom.example", "tsv_nojwt@dom.example", "json_empty_jwt@dom.example", "json_null_jwt@dom.example"):
        meta, _ = store.get_mailbox_credential(addr)
        assert meta is None, f"{addr} must NOT be misclassified as icloud_pickup"

    # 2. JSON Microsoft record with empty/null `refresh_token` must NOT bind as iCloud alias
    json_missing_rt = json.dumps(
        [
            {"email": "ms_empty_rt@outlook.com", "client_id": "", "refresh_token": ""},
            {"email": "ms_null_rt@outlook.com", "client_id": None, "refresh_token": None},
        ]
    )
    r_ms = client.post("/api/mail/import", json={"raw_text": json_missing_rt})
    assert r_ms.status_code == 200
    assert r_ms.json()["imported"] == 0
    assert r_ms.json()["invalid_lines"] == [1, 2]
    assert store.get_mailbox_credential("ms_empty_rt@outlook.com")[0] is None
    assert store.get_mailbox_credential("ms_null_rt@outlook.com")[0] is None

    # 3. JSON pickup record WITHOUT any `jwt` key still imports as `icloud_pickup` (same as CSV `email,base_url`)
    json_pickup = json.dumps(
        [{"email": "valid_pick@icloud.com", "base_url": "https://pickup.example.com/api/pickup/abc123"}]
    )
    r_pick = client.post("/api/mail/import", json={"raw_text": json_pickup})
    assert r_pick.status_code == 200
    assert r_pick.json()["imported"] == 1
    meta_p, cred_p = store.get_mailbox_credential("valid_pick@icloud.com")
    assert meta_p is not None and cred_p["kind"] == "icloud_pickup"

    # 4. JSON record with conflicting aliases (`refresh_token` vs `refreshToken`) is rejected
    json_conflict_alias = json.dumps(
        [
            {
                "email": "alias_conflict@outlook.com",
                "client_id": _CID_1,
                "refresh_token": "rt_a",
                "refreshToken": "rt_b",
            }
        ]
    )
    r_conf = client.post("/api/mail/import", json={"raw_text": json_conflict_alias})
    assert r_conf.status_code == 200
    assert r_conf.json()["imported"] == 0
    assert r_conf.json()["invalid_lines"] == [1]
    assert store.get_mailbox_credential("alias_conflict@outlook.com")[0] is None


def test_r6_p2_json_duplicate_keys_and_non_string_credentials_rejected_preserving_existing(
    tmp_path: Path,
) -> None:
    """Round 6 P2: duplicate identical JSON keys (via object_pairs_hook) and non-string credential
    values (`false`, `0`, `123`, `true`) MUST be rejected and NEVER overwrite existing accounts,
    while harmless unrecognized numeric/bool metadata fields (e.g. `id`, `active`) remain allowed."""
    store = HostStateStore(tmp_path / "data")
    client = _build_mail_test_app(store)

    # Seed existing Microsoft account
    assert (
        store.import_mailboxes_bulk(
            f"safe@outlook.com----pw----{_CID_1}----rt_original_intact\n"
        )["imported"]
        == 1
    )

    def _assert_safe_intact() -> None:
        meta, cred = store.get_mailbox_credential("safe@outlook.com")
        assert meta is not None
        assert cred["client_id"] == _CID_1
        assert cred["refresh_token"] == "rt_original_intact"

    # 1. Duplicate identical JSON key (`refresh_token` repeated twice in raw JSON text)
    dup_key_raw = (
        '[{"email": "safe@outlook.com", "client_id": "'
        + _CID_1
        + '", "refresh_token": "rt_first", "refresh_token": "rt_overwritten"}]'
    )
    r_dup = client.post("/api/mail/import", json={"raw_text": dup_key_raw})
    assert r_dup.status_code == 200
    assert r_dup.json()["imported"] == 0
    assert r_dup.json()["invalid_lines"] == [1]
    _assert_safe_intact()

    # 2. Non-string / empty / null credentials (`false`, `0`, `123`, `true`, `null`, `""`, `"   "`)
    # must NOT be coerced with str() or overwrite existing accounts
    bad_types_raw = json.dumps(
        [
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": False},
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": 0},
            {"email": "safe@outlook.com", "client_id": 12345, "refresh_token": "rt_num_cid"},
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": True},
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": None},
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": ""},
            {"email": "safe@outlook.com", "client_id": _CID_1, "refresh_token": "   "},
        ]
    )
    r_types = client.post("/api/mail/import", json={"raw_text": bad_types_raw})
    assert r_types.status_code == 200
    assert r_types.json()["imported"] == 0
    assert r_types.json()["invalid_lines"] == [1, 2, 3, 4, 5, 6, 7]
    _assert_safe_intact()

    # 3. Duplicate root container key fails cleanly at file level
    dup_root_raw = '{"accounts": [], "accounts": [{"email": "x@outlook.com", "client": "c", "refreshToken": "r"}]}'
    r_root = client.post(
        "/api/mail/import",
        json={"files": [{"filename": "dup_root.json", "content": dup_root_raw}]},
    )
    assert r_root.status_code == 200
    assert r_root.json()["imported"] == 0
    assert r_root.json()["failed_files"] == ["dup_root.json"]
    assert "重复键" in r_root.json()["file_results"][0]["error"]

    # 4. Valid Maildesk JSON with harmless extra non-credential metadata (`id`, `active`) still imports cleanly
    valid_meta_raw = json.dumps(
        [
            {
                "id": 42,
                "active": True,
                "email": "meta_ok@outlook.com",
                "client": _CID_2,
                "refreshToken": "rt_meta_ok",
            }
        ]
    )
    r_ok = client.post("/api/mail/import", json={"raw_text": valid_meta_raw})
    assert r_ok.status_code == 200
    assert r_ok.json()["imported"] == 1
    assert r_ok.json()["invalid_count"] == 0
    assert store.get_mailbox_credential("meta_ok@outlook.com")[1]["refresh_token"] == "rt_meta_ok"

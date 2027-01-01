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

    # Unrecognized CSV header produces explicit error
    bogus_csv = "foo,bar\n1,2\n"
    res_bogus = store.import_mailboxes_files([{"filename": "bogus.csv", "content": bogus_csv}])
    assert res_bogus["imported"] == 0
    assert res_bogus["failed_files"] == ["bogus.csv"]
    assert res_bogus["file_results"][0]["error"]
    assert res_bogus["file_results"][0]["invalid_lines"] == [1, 2]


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

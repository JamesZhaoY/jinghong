"""Offline tests for retained evidence indexing, lifecycle, memory and safety."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import host.evidence_index as evidence_index_mod
import host.evidence_store as evidence_store_mod
from host.evidence_index import EvidenceCenter
from host.evidence_memory import (
    MAX_CONCLUSION_EVIDENCE_IDS,
    MAX_CONCLUSIONS,
    MAX_READ_IDS,
    MAX_RECENT_REFS,
    EvidenceMemory,
)
from host.evidence_store import EvidenceStore, redact_evidence_value
from host.state_db import HostStateStore


def _make_env(tmp_path: Path) -> tuple[HostStateStore, EvidenceStore, EvidenceCenter]:
    data_dir = tmp_path / "data"
    host_store = HostStateStore(data_dir)
    evidence_store = EvidenceStore(data_dir / "tool_evidence")
    center = EvidenceCenter(evidence_store, host_store)
    return host_store, evidence_store, center


def _age_record(store: EvidenceStore, run_id: str, evidence_id: str, *, expires_delta: float) -> Path:
    load = store.load_record(run_id, evidence_id)
    assert load is not None
    fp, record, _mtime = load
    record["expires_at"] = time.time() + expires_delta
    store.save_record(run_id, evidence_id, record)
    return fp


def test_evidence_store_put_read_purge_remains_compatible(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "evidence")
    payload = {
        "network": {"entries": [{"url": "https://example.test/a"}, {"url": "https://example.test/b"}]},
        "stdout": "x" * 200,
    }
    ref = store.put("run_compat01", payload, tool="browser_har")
    for key in ("truncated", "evidence_id", "tool", "total_chars", "summary", "hint"):
        assert key in ref
    assert ref["truncated"] is True
    assert ref["tool"] == "browser_har"
    assert ref["summary"]["network"]["entries"]["length"] == 2

    evidence_ref = ref["evidence_ref"]
    assert evidence_ref["run_id"] == "run_compat01"
    assert evidence_ref["evidence_id"] == ref["evidence_id"]
    assert evidence_ref["kind"] == "tool"
    assert evidence_ref["retained"] is False
    assert len(evidence_ref["sha256"]) == 64

    record_file = tmp_path / "evidence" / "run_compat01" / f"{ref['evidence_id']}.json"
    record = json.loads(record_file.read_text(encoding="utf-8"))
    expected_hash = hashlib.sha256(
        json.dumps(record["payload"], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert record["sha256"] == expected_hash
    assert ref["total_chars"] == len(json.dumps(record["payload"], ensure_ascii=False))

    page1 = store.read("run_compat01", ref["evidence_id"], path="network.entries.0.url", offset=0, limit=8)
    assert page1["content"] == "https://"
    assert page1["next_offset"] == 8
    assert "evidence_ref" in page1
    page2 = store.read("run_compat01", ref["evidence_id"], path="network.entries.0.url", offset=8, limit=100)
    assert page1["content"] + page2["content"] == "https://example.test/a"

    store.purge_run("run_compat01")
    assert not (tmp_path / "evidence" / "run_compat01").exists()


def test_secrets_are_redacted_before_store_and_during_legacy_read_pagination(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "evidence")
    secret = "fake_secret_alpha_01"
    nested_secret = "fake_secret_beta_02"
    ref = store.put(
        "run_redact01",
        {"stdout": "login ok", "api_key": secret, "nested": {"password": nested_secret}},
        tool="http",
    )
    record_file = tmp_path / "evidence" / "run_redact01" / f"{ref['evidence_id']}.json"
    stored = record_file.read_text(encoding="utf-8")
    assert secret not in stored
    assert nested_secret not in stored
    assert "[redacted]" in stored
    read = store.read("run_redact01", ref["evidence_id"])
    assert secret not in json.dumps(read, ensure_ascii=False)
    assert nested_secret not in json.dumps(read, ensure_ascii=False)

    # Simulate a legacy raw record containing a secret, then read with a pagination window
    # that crosses the secret. Redaction must happen before slicing.
    legacy_dir = tmp_path / "evidence" / "run_legacy02"
    legacy_dir.mkdir(parents=True)
    legacy_id = "ev_legacy0001"
    known = "fake_secret_gamma_03"
    legacy_payload = {"stdout": "a" * 50 + known + "b" * 50}
    (legacy_dir / f"{legacy_id}.json").write_text(
        json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8"
    )
    first = store.read(
        "run_legacy02",
        legacy_id,
        path="stdout",
        offset=0,
        limit=70,
        secret_pairs=[("vault_1", known)],
    )
    second = store.read(
        "run_legacy02",
        legacy_id,
        path="stdout",
        offset=70,
        limit=200,
        secret_pairs=[("vault_1", known)],
    )
    combined = first["content"] + second["content"]
    assert known not in combined
    assert known not in first["content"]
    assert known not in second["content"]
    assert "{{vault:vault_1}}" in combined
    assert "a" * 20 in combined and "b" * 20 in combined


def test_har_redaction_and_old_index_upgrade(tmp_path):
    host, store, center = _make_env(tmp_path)
    run_id = "run_har01"
    payload = {
        "headers": [{"name": "Cookie", "value": "first=sampleAA"},
                    {"name": "Authorization", "value": "Basic sampleBB"},
                    {"name": "Content-Type", "value": "text/plain"}],
        "queryString": [{"name": "access_token", "value": "sampleCC"}],
        "text": "Cookie: first=sampleDD; second=sampleEE\r\nX-Other: text/plain",
    }
    key = store.put(run_id, payload, tool="read")["evidence_id"]
    other = store.put(run_id, {}, tool="read")["evidence_id"]
    path, record, _ = store.load_record(run_id, key)
    assert "sample" not in path.read_text()
    assert "text/plain" in store.read(run_id, key)["content"]
    assert "sample" not in center.compare(run_id, key, other)["left"]
    center.list(run_id)
    record["payload"] = payload
    path.write_text(json.dumps(record))
    with sqlite3.connect(center.index_path) as conn:
        conn.execute("PRAGMA user_version = 0")
        conn.execute("UPDATE evidence_index SET file_mtime=?, file_size=? WHERE evidence_id=?",
                     (path.stat().st_mtime, path.stat().st_size, key))
    upgraded = EvidenceCenter(store, host)
    upgraded.purge_expired()
    assert "sample" not in path.read_text()
    assert upgraded.get(run_id, key)["sha256"] == record["sha256"]


def test_delete_serializes_with_retain(tmp_path, monkeypatch):
    _, store, center = _make_env(tmp_path)
    run_id = "run_race01"
    key = store.put(run_id, {"data": "test"}, tool="read")["evidence_id"]
    path, snapshot, _ = store.load_record(run_id, key)
    saving, resume, deleting = threading.Event(), threading.Event(), threading.Event()
    save = store.save_record

    def pause_save(*args, **kwargs):
        saving.set()
        assert resume.wait(5)
        return save(*args, **kwargs)

    def purge():
        deleting.set()
        center.purge_run(run_id)

    monkeypatch.setattr(store, "save_record", pause_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        retain = pool.submit(center.retain, run_id, key, "keep")
        assert saving.wait(5)
        deletion = pool.submit(purge)
        assert deleting.wait(5)
        resume.set()
        retain.result(timeout=5)
        deletion.result(timeout=5)
    assert not path.parent.exists()
    assert center._get_index().get_row(run_id, key) is None
    with pytest.raises(KeyError):
        save(run_id, key, snapshot)


def test_evidence_center_index_metadata_duplicate_register_and_pagination(tmp_path: Path) -> None:
    _host_store, store, center = _make_env(tmp_path)
    run_id = "run_index01"
    first = store.put(
        run_id,
        {"steps": [{"action": "open"}, {"action": "submit"}], "needle": "needle-alpha"},
        tool="browser_snapshot",
    )
    second = store.put(
        run_id,
        {"har": {"entries": [{"url": "https://x.test/api"}]}},
        tool="browser_har",
        kind="har",
        tags=["api", "login"],
        source_call_id="call_2",
    )
    store.put(run_id, {"log": "third"}, tool="sandbox", kind="log")

    assert center.index_existing(run_id) == 3
    listed = center.list(run_id)
    assert listed["total"] == 3
    assert len(listed["items"]) == 3
    for item in listed["items"]:
        for key in (
            "run_id",
            "evidence_id",
            "tool",
            "created_at",
            "chars",
            "sha256",
            "kind",
            "tags",
            "source_call_id",
            "expires_at",
            "retained",
            "summary",
        ):
            assert key in item
        assert isinstance(item["retained"], bool)

    item2 = center.get(run_id, second["evidence_id"])
    assert item2 is not None
    assert item2["kind"] == "har"
    assert item2["tags"] == ["api", "login"]
    assert item2["source_call_id"] == "call_2"
    assert item2["summary"]["har"]["entries"]["length"] == 1

    # Duplicate registration is idempotent and never creates a second row.
    again = center.register(
        run_id,
        second["evidence_id"],
        kind="har",
        tags=["api", "login"],
        source_call_id="call_2",
    )
    assert again["evidence_id"] == second["evidence_id"]
    assert center.list(run_id)["total"] == 3
    center.register(run_id, first["evidence_id"], source_call_id="call_1", kind="snapshot", tags=["net"])
    updated = center.get(run_id, first["evidence_id"])
    assert updated is not None
    assert updated["source_call_id"] == "call_1"
    assert updated["kind"] == "snapshot"
    assert updated["tags"] == ["net"]

    page = center.list(run_id, limit=2, offset=1)
    assert page["total"] == 3
    assert len(page["items"]) == 2
    page_ids = {item["evidence_id"] for item in page["items"]}
    full_ids = {item["evidence_id"] for item in center.list(run_id)["items"]}
    assert page_ids.issubset(full_ids)

    assert center.list(run_id, kind="har")["total"] == 1
    assert center.list(run_id, query="api")["total"] >= 1
    assert center.list(run_id, query="network_nonexistent")["total"] == 0

    # Search must find body values on demand without persisting a second body copy in SQLite.
    index_bytes = center.index_path.read_bytes()
    assert b"needle-alpha" not in index_bytes
    hits = center.search(run_id, "needle-alpha", limit=10)
    assert [hit["evidence_id"] for hit in hits] == [first["evidence_id"]]
    assert len(center.search(run_id, "needle", limit=1)) <= 1


def test_lifecycle_ttl_retain_release_and_purge(tmp_path: Path) -> None:
    _host_store, store, center = _make_env(tmp_path)
    run_id = "run_life01"
    ref = store.put(run_id, {"stdout": "expiring"}, tool="sandbox")
    ev_id = ref["evidence_id"]
    _age_record(store, run_id, ev_id, expires_delta=-10)

    with pytest.raises(KeyError):
        store.read(run_id, ev_id)
    assert center.list(run_id)["total"] == 0
    expired_listing = center.list(run_id, include_expired=True)
    assert expired_listing["total"] == 1
    assert expired_listing["items"][0]["expired"] is True

    retained = center.retain(run_id, ev_id, "keep for audit")
    assert retained["retained"] is True
    assert retained["retain_reason"] == "keep for audit"
    assert store.read(run_id, ev_id, path="stdout")["content"] == "expiring"
    assert center.purge_expired(run_id, now=time.time() + 3600) == 0
    assert center.list(run_id)["total"] == 1
    assert center.get(run_id, ev_id) is not None

    released = center.release(run_id, ev_id)
    assert released["retained"] is False
    assert released["retain_reason"] == ""
    with pytest.raises(KeyError):
        store.read(run_id, ev_id)
    assert center.purge_expired(run_id, now=time.time() + 3600) == 1
    assert center.get(run_id, ev_id) is None
    assert center.list(run_id, include_expired=True)["total"] == 0

    other = store.put(run_id, {"stdout": "keep"}, tool="sandbox")
    center.retain(run_id, other["evidence_id"], "important")
    center.purge_run(run_id)
    assert not (tmp_path / "data" / "tool_evidence" / run_id).exists()
    assert center.get(run_id, other["evidence_id"]) is None
    assert center.list(run_id, include_expired=True)["total"] == 0


def test_prune_exempts_retained_from_age_and_count_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _host_store, store, center = _make_env(tmp_path)
    run_id = "run_prune01"
    keep = store.put(run_id, {"stdout": "keep"}, tool="sandbox")
    drop = store.put(run_id, {"stdout": "drop"}, tool="sandbox")
    center.retain(run_id, keep["evidence_id"], "retained")
    keep_fp = _age_record(store, run_id, keep["evidence_id"], expires_delta=-10)
    drop_fp = _age_record(store, run_id, drop["evidence_id"], expires_delta=-10)
    old = time.time() - 10 * 24 * 3600
    os.utime(keep_fp, (old, old))
    os.utime(drop_fp, (old, old))

    store.put(run_id, {"stdout": "trigger"}, tool="sandbox")
    assert keep_fp.exists()
    assert not drop_fp.exists()

    # Exempt retained files from the 200-file (patched to 2) limit as well.
    monkeypatch.setattr(evidence_store_mod, "_MAX_FILES_PER_RUN", 2)
    monkeypatch.setattr(evidence_store_mod, "_MAX_AGE_SECONDS", 100)
    run_count = "run_prune02"
    retained_ids: list[str] = []
    for idx in range(2):
        ref = store.put(run_count, {"stdout": f"keep-{idx}"}, tool="sandbox", expires_at=time.time() + 10000)
        center.retain(run_count, ref["evidence_id"], "retained")
        retained_ids.append(ref["evidence_id"])
    nonretained: list[str] = []
    for idx in range(3):
        ref = store.put(
            run_count,
            {"stdout": f"drop-{idx}"},
            tool="sandbox",
            expires_at=time.time() + 10000,
        )
        nonretained.append(ref["evidence_id"])
    remaining = {item["evidence_id"] for item in center.list(run_count, include_expired=True)["items"]}
    assert set(retained_ids).issubset(remaining)
    assert len(retained_ids) == 2
    assert len(nonretained) == 3
    assert len([ev for ev in remaining if ev in nonretained]) <= 2


def test_run_id_evidence_id_path_and_symlink_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "evidence"
    store = EvidenceStore(root)
    center = EvidenceCenter(store, object())

    for bad_run in ("", "../escape", "run with space", ".", "run/child", "run\\child"):
        with pytest.raises(ValueError):
            store.put(bad_run, {"x": 1}, tool="x")

    # Tail '-' and '_' and legacy '__' are preserved as distinct run directories.
    r_dash = store.put("run_tail-", {"a": 1}, tool="x")
    r_under = store.put("run_tail_", {"a": 2}, tool="x")
    store.put("run__legacy", {"a": 3}, tool="x")
    assert (root / "run_tail-").is_dir()
    assert (root / "run_tail_").is_dir()
    assert (root / "run__legacy").is_dir()
    assert r_dash["evidence_id"] != r_under["evidence_id"]

    ref = store.put("run_path01", {"nested": {"value": "ok"}}, tool="x")
    ev_id = ref["evidence_id"]
    for bad_path in ("../../etc/passwd", "/etc/passwd", "a/../b", "..", "nested\\value"):
        with pytest.raises(ValueError):
            store.read("run_path01", ev_id, path=bad_path)
    for bad_id in ("../ev_12345678", "ev/123", "ev_123", "ev_" + "x" * 41):
        with pytest.raises(ValueError):
            store.read("run_path01", bad_id)

    other = store.put("run_path02", {"nested": {"value": "other"}}, tool="x")
    assert center.get("run_path02", ev_id) is None
    assert store.read("run_path02", other["evidence_id"])["content"]
    with pytest.raises(KeyError):
        store.read("run_path02", ev_id)
    with pytest.raises(KeyError):
        center.compare("run_path02", ev_id, other["evidence_id"])

    outside = tmp_path / "outside"
    outside.mkdir()
    secret_file = outside / "outside.json"
    secret_file.write_text(json.dumps({"payload": {"value": "outside-secret"}}), encoding="utf-8")
    (root / "run_symlink").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        store.put("run_symlink", {"x": 1}, tool="x")
    with pytest.raises(ValueError):
        store.read("run_symlink", "ev_12345678")

    run_dir = root / "run_file_link"
    run_dir.mkdir(parents=True)
    link_id = "ev_symlink0001"
    (run_dir / f"{link_id}.json").symlink_to(secret_file)
    with pytest.raises(ValueError):
        store.read("run_file_link", link_id)
    center.index_existing("run_file_link")
    assert center.list("run_file_link", include_expired=True)["total"] == 0
    store.purge_run("run_file_link")
    assert secret_file.exists()


def test_compare_redacts_and_marks_truncated_unknown(tmp_path: Path) -> None:
    host_store, store, center = _make_env(tmp_path)
    run_id = "run_cmp01"
    secret = "sk-fakecompare1234567890"
    left = store.put(
        run_id,
        {"body": "common-prefix " + secret + " tail", "small": "left-api_key=" + secret},
        tool="http",
    )
    right = store.put(
        run_id,
        {"body": "common-prefix " + secret + " tail", "small": "right"},
        tool="http",
    )
    compared = center.compare(run_id, left["evidence_id"], right["evidence_id"], path="body")
    assert compared["truncated"] is False
    assert compared["same"] is True
    assert secret not in compared["left"]
    assert secret not in compared["right"]
    assert "[redacted]" in compared["left"]

    small = center.compare(run_id, left["evidence_id"], right["evidence_id"], path="small")
    assert small["same"] is False
    assert secret not in small["left"]
    assert "[redacted]" in small["left"]

    big_left = store.put(run_id, {"text": "A" * 25000}, tool="http")
    big_right = store.put(run_id, {"text": "A" * 25000}, tool="http")
    truncated = center.compare(run_id, big_left["evidence_id"], big_right["evidence_id"], path="text")
    assert truncated["truncated"] is True
    assert truncated["same"] is None
    assert truncated["prefix_same"] is True

    # Known vault secrets supplied by HostStateStore are also removed from compare output.
    vault_secret = "fake_secret_vault_05"
    entry = host_store.create_vault_entry(
        site="example.test",
        kind="account",
        label="demo",
        account="demo@example.test",
        secret=vault_secret,
    )
    raw_dir = tmp_path / "data" / "tool_evidence" / "run_cmp02"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_id = "ev_legacycmp01"
    (raw_dir / f"{raw_id}.json").write_text(
        json.dumps({"payload": {"stdout": f"leaked {vault_secret} here"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    leaked = center.compare("run_cmp02", raw_id, raw_id, path="stdout")
    assert vault_secret not in leaked["left"]
    assert f"{{{{vault:{entry['id']}}}}}" in leaked["left"]


def test_index_existing_normalizes_legacy_records_without_store_rewriting_sensitive_body(tmp_path: Path) -> None:
    _host_store, store, center = _make_env(tmp_path)
    run_dir = tmp_path / "data" / "tool_evidence" / "run_legacy03"
    run_dir.mkdir(parents=True, exist_ok=True)
    legacy_id = "ev_legacy0003"
    raw_payload = {"stdout": "old", "password": "fake_secret_legacy_06"}
    (run_dir / f"{legacy_id}.json").write_text(
        json.dumps(
            {
                "evidence_id": legacy_id,
                "tool": "legacy_tool",
                "created_at": 1000.0,
                "chars": 999,
                "sha256": "old-short-hash",
                "payload": raw_payload,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert center.index_existing("run_legacy03") == 1
    item = center.get("run_legacy03", legacy_id)
    assert item is not None
    assert item["tool"] == "legacy_tool"
    assert item["chars"] > 0
    assert len(item["sha256"]) == 64
    record_text = (run_dir / f"{legacy_id}.json").read_text(encoding="utf-8")
    assert "fake_secret_legacy_06" not in record_text
    assert "[redacted]" in record_text
    center.purge_expired("run_legacy03", now=time.time() + 10 * 24 * 3600)
    assert center.get("run_legacy03", legacy_id) is None


def test_concurrent_index_writes_and_sqlite_lock_retry(tmp_path: Path) -> None:
    host_store, store, center = _make_env(tmp_path)
    run_id = "run_concur01"
    refs = [store.put(run_id, {"i": i, "needle": f"value-{i}"}, tool="sandbox") for i in range(8)]
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        local_center = EvidenceCenter(store, host_store)
        try:
            local_center.index_existing(run_id)
            local_center.list(run_id, query="value")
            local_center.search(run_id, f"value-{idx}")
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(idx,)) for idx in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert center.list(run_id)["total"] == len(refs)

    index_path = center.index_path
    conn = sqlite3.connect(
        str(index_path), isolation_level=None, timeout=1.0, check_same_thread=False
    )
    conn.execute("PRAGMA busy_timeout=1000;")
    conn.execute("BEGIN IMMEDIATE")

    def release_lock() -> None:
        try:
            conn.execute("COMMIT")
        finally:
            conn.close()

    timer = threading.Timer(0.25, release_lock)
    timer.start()
    try:
        registered = center.register(run_id, refs[0]["evidence_id"], source_call_id="concurrent")
        assert registered["source_call_id"] == "concurrent"
    finally:
        timer.join()


def test_corrupt_evidence_is_removed_from_index_during_sync(tmp_path: Path) -> None:
    _host_store, store, center = _make_env(tmp_path)
    run_id = "run_corrupt01"
    ref = store.put(run_id, {"stdout": "valid"}, tool="sandbox")
    assert center.index_existing(run_id) == 1
    fp = tmp_path / "data" / "tool_evidence" / run_id / f"{ref['evidence_id']}.json"
    fp.write_text("{broken json", encoding="utf-8")
    assert center.list(run_id)["total"] == 0
    assert center.get(run_id, ref["evidence_id"]) is None


def test_center_and_memory_construct_without_database_or_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "unused"
    store = EvidenceStore(root)

    def fail_connect(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("construction must not open sqlite")

    monkeypatch.setattr(evidence_index_mod.sqlite3, "connect", fail_connect)
    center = EvidenceCenter(store, object())
    memory = EvidenceMemory(SimpleNamespace(data_dir=tmp_path / "mem"))
    assert center.evidence_store is store
    assert memory.store is not None
    assert not root.exists()
    assert not (tmp_path / "mem").exists()


def test_redaction_is_linear_and_strict_about_placeholders_and_dynamic_keys() -> None:
    started = time.perf_counter()
    large = redact_evidence_value("x" * 400000)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5
    assert large == "x" * 400000

    for risky in (
        "$real-password-value",
        "[real-password-value]",
        "<real-password-value>",
        "{{not-a-vault-reference}}",
        "plain-real-password",
    ):
        redacted = redact_evidence_value({"password": risky})
        assert redacted["password"] == "[redacted]"

    dynamic_secret = "{{SECRET_c2dn6vxj}}"
    payload = {
        dynamic_secret: "value",
        "nested": {dynamic_secret: "value"},
        "password": {dynamic_secret: "value", "access_token": dynamic_secret},
    }
    redacted = redact_evidence_value(payload, secret_pairs=[("vault_1", dynamic_secret)])
    blob = json.dumps(redacted, ensure_ascii=False)
    assert dynamic_secret not in blob
    assert "{{vault:vault_1}}" in blob
    assert "[redacted]" in blob
    assert redact_evidence_value(
        {"api_key": "{{vault:provider:p1}}"},
        secret_pairs=[("provider:p1", "provider-secret-value")],
    ) == {"api_key": "{{vault:provider:p1}}"}

    for raw, leaked in (
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        ("csrf=abcdef123456", "abcdef123456"),
        ("passphrase=somepassphrase", "somepassphrase"),
    ):
        out = redact_evidence_value(raw)
        assert leaked not in out
        assert "[redacted]" in out


def test_center_redacts_metadata_with_newly_added_vault_secret(tmp_path: Path) -> None:
    host_store, _store, center = _make_env(tmp_path)
    run_id = "run_late_redact01"
    secret = "later_added_secret_value_987"
    run_dir = tmp_path / "data" / "tool_evidence" / run_id
    run_dir.mkdir(parents=True)
    evidence_id = "ev_legacy0099"
    (run_dir / f"{evidence_id}.json").write_text(
        json.dumps(
            {
                "tool": f"upload-{secret}",
                "tags": [f"tag-{secret}"],
                "payload": {"stdout": "ok"},
            }
        ),
        encoding="utf-8",
    )
    center.index_existing(run_id)
    assert secret in center.list(run_id)["items"][0]["tool"]

    entry = host_store.create_vault_entry(
        site="example.test",
        kind="account",
        label="late",
        account="demo@example.test",
        secret=secret,
    )
    item = center.list(run_id)["items"][0]
    assert secret not in json.dumps(item, ensure_ascii=False)
    assert f"{{{{vault:{entry['id']}}}}}" in item["tool"]
    assert f"{{{{vault:{entry['id']}}}}}" in item["tags"][0]


def test_evidence_memory_roundtrip_limits_redaction_and_clear(tmp_path: Path) -> None:
    data_dir = tmp_path / "memory"
    host_store = HostStateStore(data_dir)
    memory = EvidenceMemory(host_store)
    empty = memory.snapshot("run_mem01")
    assert empty["run_id"] == "run_mem01"
    assert empty["read_ids"] == []
    assert empty["recent_refs"] == []
    assert empty["conclusions"] == []
    assert empty["last_query"] == ""
    assert empty["last_path"] == ""
    ev1 = "ev_mem00001"
    ev2 = "ev_mem00002"
    memory.record("run_mem01", ev1, ref_line="[ev_mem00001] first", query="login", path="form")
    memory.record("run_mem01", ev2, ref_line="[ev_mem00002] second")
    memory.record("run_mem01", ev1, ref_line="[ev_mem00001] first")
    snap = memory.snapshot("run_mem01")
    assert snap["read_ids"] == [ev2, ev1]
    assert snap["recent_refs"] == ["[ev_mem00002] second", "[ev_mem00001] first"]
    assert snap["last_query"] == "login"
    assert snap["last_path"] == "form"

    # New instance hydrates the persisted snapshot.
    assert EvidenceMemory(host_store).hydrate("run_mem01")["read_ids"] == [ev2, ev1]

    secret = "sk-fakememory1234567890"
    conclusion = memory.mark_conclusion(
        "run_mem01",
        f"found token {secret}",
        [ev1, ev2, ev1],
    )
    assert secret not in conclusion["summary"]
    assert "[redacted]" in conclusion["summary"]
    assert conclusion["evidence_ids"] == [ev1, ev2]
    assert memory.snapshot("run_mem01")["conclusions"][-1]["summary"] == conclusion["summary"]

    late_secret = "fake_secret_memory_11"
    memory.record("run_mem_late", ev1, ref_line=f"line {late_secret}")
    late_entry = host_store.create_vault_entry(
        site="memory.test",
        kind="account",
        label="late",
        account="demo@example.test",
        secret=late_secret,
    )
    late_snapshot = memory.snapshot("run_mem_late")
    assert late_secret not in json.dumps(late_snapshot, ensure_ascii=False)
    assert f"{{{{vault:{late_entry['id']}}}}}" in late_snapshot["recent_refs"][0]

    for idx in range(MAX_READ_IDS + 25):
        ev = f"ev_{idx:08d}"
        memory.record("run_mem01", ev, ref_line=f"ref-{idx}")
    for idx in range(MAX_CONCLUSIONS + 5):
        memory.mark_conclusion(
            "run_mem01",
            f"conclusion-{idx}",
            [f"ev_{j:08d}" for j in range(MAX_CONCLUSION_EVIDENCE_IDS + 5)],
        )
    bounded = memory.snapshot("run_mem01")
    assert len(bounded["read_ids"]) == MAX_READ_IDS
    assert len(bounded["recent_refs"]) == MAX_RECENT_REFS
    assert len(bounded["conclusions"]) == MAX_CONCLUSIONS
    assert all(len(c["evidence_ids"]) <= MAX_CONCLUSION_EVIDENCE_IDS for c in bounded["conclusions"])

    with pytest.raises(ValueError):
        memory.record("run_mem01", "../escape")
    with pytest.raises(ValueError):
        memory.record("bad run", ev1)
    with pytest.raises(ValueError):
        memory.mark_conclusion("run_mem01", "", [ev1])

    memory.clear_run("run_mem01")
    assert memory.snapshot("run_mem01")["read_ids"] == []
    assert memory.snapshot("run_mem01")["conclusions"] == []

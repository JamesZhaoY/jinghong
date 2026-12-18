"""Tests for proxy pool deduplication by tested exit IP."""

from __future__ import annotations

from pathlib import Path

from host.state_db import HostStateStore


def test_dedupe_proxies_by_exit_ip_keeps_best_and_preserves_untested(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    store.add_proxy_entries_bulk(
        "\n".join(
            [
                "socks5h://127.0.0.1:24001",
                "socks5h://127.0.0.1:24002",
                "socks5h://127.0.0.1:24003",
                "socks5h://127.0.0.1:24004",
                "socks5h://127.0.0.1:24005",
            ]
        ),
        region_default="us",
    )
    rows = store.list_proxies()
    assert len(rows) == 5
    by_label = {r["label"]: r["id"] for r in rows}

    # Three ports share exit IP 1.1.1.1: 24001 error (50ms), 24002 ok (320ms), 24003 ok (110ms) -> keep 24003.
    store.update_proxy_health(by_label["127.0.0.1:24001"], status="error", last_exit_ip="1.1.1.1", last_latency_ms=50.0)
    store.update_proxy_health(by_label["127.0.0.1:24002"], status="ok", last_exit_ip="1.1.1.1", last_latency_ms=320.0)
    store.update_proxy_health(by_label["127.0.0.1:24003"], status="ok", last_exit_ip="1.1.1.1", last_latency_ms=110.0)
    # One unique exit IP 2.2.2.2 -> keep 24004.
    store.update_proxy_health(by_label["127.0.0.1:24004"], status="ok", last_exit_ip="2.2.2.2", last_latency_ms=180.0)
    # 24005 remains untested (empty last_exit_ip) -> untouched.

    res = store.dedupe_proxies_by_exit_ip()
    assert res["removed"] == 2
    assert res["unique_ips"] == 2
    assert res["kept"] == 2
    assert res["skipped_protected"] == 0

    remaining = {r["label"] for r in store.list_proxies()}
    assert remaining == {"127.0.0.1:24003", "127.0.0.1:24004", "127.0.0.1:24005"}

    # Secrets for removed proxies must also be cleaned.
    sec_proxies = store._read_secrets().get("proxies", {})
    assert by_label["127.0.0.1:24001"] not in sec_proxies
    assert by_label["127.0.0.1:24002"] not in sec_proxies
    assert by_label["127.0.0.1:24003"] in sec_proxies

    # Idempotent on second run.
    res2 = store.dedupe_proxies_by_exit_ip()
    assert res2["removed"] == 0
    assert res2["unique_ips"] == 2
    assert res2["kept"] == 2


def test_dedupe_protects_leases_rotating_keys_invalid_ips_and_supports_dry_run(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    store.add_proxy_entries_bulk(
        "\n".join(
            [
                "socks5h://127.0.0.1:25001",
                "socks5h://127.0.0.1:25002",
                "socks5h://127.0.0.1:25003",
                "socks5h://127.0.0.1:25004",
            ]
        ),
        region_default="us",
    )
    # Add a rotating ghostproxies_key entry directly via bulk import format
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO proxy_entries (id, label, kind, protocol, region_default, masked_value, status, last_exit_ip, last_latency_ms, created_at)
            VALUES ('px_ghost_1', 'GhostKey1', 'ghostproxies_key', 'http', 'us', 'gp***', 'active', '8.8.8.8', 500.0, 1.0)
            """
        )

    rows = {r["label"]: r["id"] for r in store.list_proxies()}
    # 25001 (protected lease, slower) vs 25002 (faster) both on 8.8.8.8
    store.update_proxy_health(rows["127.0.0.1:25001"], status="ok", last_exit_ip="8.8.8.8", last_latency_ms=400.0)
    store.update_proxy_health(rows["127.0.0.1:25002"], status="ok", last_exit_ip="8.8.8.8", last_latency_ms=50.0)
    # 25003 & 25004 have private/invalid exit IPs -> must NEVER be deduped
    store.update_proxy_health(rows["127.0.0.1:25003"], status="ok", last_exit_ip="127.0.0.1", last_latency_ms=10.0)
    store.update_proxy_health(rows["127.0.0.1:25004"], status="ok", last_exit_ip="127.0.0.1", last_latency_ms=20.0)

    # Dry-run previews removal without mutating DB
    preview = store.dedupe_proxies_by_exit_ip(protected_ids={rows["127.0.0.1:25001"]}, dry_run=True)
    assert preview["dry_run"] is True
    assert preview["removed"] == 1
    assert len(store.list_proxies()) == 5

    # Execute: keeps protected 25001 (deletes 25002), keeps ghostproxies_key, keeps both 127.0.0.1 rows
    applied = store.dedupe_proxies_by_exit_ip(protected_ids={rows["127.0.0.1:25001"]}, dry_run=False)
    assert applied["removed"] == 1
    remaining_labels = {r["label"] for r in store.list_proxies()}
    assert "127.0.0.1:25001" in remaining_labels
    assert "127.0.0.1:25002" not in remaining_labels
    assert "GhostKey1" in remaining_labels
    assert "127.0.0.1:25003" in remaining_labels and "127.0.0.1:25004" in remaining_labels

    # CGNAT / RFC 6598 non-global IPs (e.g. 100.64.0.1, 100.100.100.200) must also be skipped
    assert store._normalize_dedupe_exit_ip("100.64.0.1") == ""
    assert store._normalize_dedupe_exit_ip("100.100.100.200") == ""
    assert store._normalize_dedupe_exit_ip("::ffff:100.100.100.200") == ""
    assert store._normalize_dedupe_exit_ip("2001:4860:4860:0000:0000:0000:0000:8888") == "2001:4860:4860::8888"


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
    assert res == {"removed": 2, "unique_ips": 2, "kept": 2}

    remaining = {r["label"] for r in store.list_proxies()}
    assert remaining == {"127.0.0.1:24003", "127.0.0.1:24004", "127.0.0.1:24005"}

    # Secrets for removed proxies must also be cleaned.
    sec_proxies = store._read_secrets().get("proxies", {})
    assert by_label["127.0.0.1:24001"] not in sec_proxies
    assert by_label["127.0.0.1:24002"] not in sec_proxies
    assert by_label["127.0.0.1:24003"] in sec_proxies

    # Idempotent on second run.
    res2 = store.dedupe_proxies_by_exit_ip()
    assert res2 == {"removed": 0, "unique_ips": 2, "kept": 2}

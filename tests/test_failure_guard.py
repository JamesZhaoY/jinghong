"""Repeat-failure breaker: fingerprinting, threshold, clearing and scoping."""

from __future__ import annotations

from host.failure_guard import (
    RepeatFailureGuard,
    error_class,
    fingerprint,
)


FORBIDDEN = {"error": "403 Forbidden", "error_kind": "config"}
SUCCESS = {"status": 200, "ok": True}


def test_fingerprint_ignores_key_order_and_bookkeeping() -> None:
    a = fingerprint("browser_goto", {"url": "https://x", "browser_id": "b1"})
    b = fingerprint("browser_goto", {"browser_id": "b1", "url": "https://x"})
    c = fingerprint(
        "browser_goto",
        {"url": "https://x", "browser_id": "b1", "_depends_on": ["x"], "tool_call_id": "t1", "ts": 1},
    )
    assert a == b == c


def test_fingerprint_distinguishes_real_input_changes() -> None:
    base = fingerprint("browser_goto", {"url": "https://x", "browser_id": "b1"})
    assert base != fingerprint("browser_goto", {"url": "https://x", "browser_id": "b2"})
    assert base != fingerprint("browser_goto", {"url": "https://y", "browser_id": "b1"})
    assert base != fingerprint("protocol_http_request", {"url": "https://x", "browser_id": "b1"})


def test_error_class_reads_structured_kind_then_message() -> None:
    assert error_class(SUCCESS) == ""
    assert error_class(FORBIDDEN) == "config"
    assert error_class({"error": "HTTP 429 Too Many Requests"}) == "429"
    assert error_class({"ok": False, "reason": "vision_call_failed"}) == "vision_call_failed"
    assert error_class({"error": "something odd"}) == "error"
    assert error_class("plain string") == "unknown"


def test_trips_on_threshold_and_stays_suppressed() -> None:
    guard = RepeatFailureGuard(threshold=3)
    args = {"url": "https://x"}
    assert [guard.observe("protocol_http_request", args, FORBIDDEN).tripped for _ in range(3)] == [
        False,
        False,
        True,
    ]
    assert guard.is_suppressed("protocol_http_request", args)
    assert guard.repeat_count("protocol_http_request", args) == 3

    verdict = guard.observe("protocol_http_request", args, FORBIDDEN)
    assert verdict.tripped and verdict.count == 4
    assert verdict.as_payload()["error_kind"] == "repeat_failure"
    assert verdict.as_payload()["attempts"] == 4


def test_success_clears_the_counter() -> None:
    guard = RepeatFailureGuard(threshold=2)
    args = {"url": "https://x"}
    guard.observe("browser_goto", args, {"error": "timeout", "error_kind": "retryable"})
    guard.observe("browser_goto", args, SUCCESS)
    assert guard.repeat_count("browser_goto", args) == 0
    assert not guard.is_suppressed("browser_goto", args)
    assert not guard.observe("browser_goto", args, {"error": "timeout", "error_kind": "retryable"}).tripped


def test_different_variants_do_not_share_a_counter() -> None:
    guard = RepeatFailureGuard(threshold=2)
    guard.observe("browser_goto", {"url": "https://a"}, FORBIDDEN)
    guard.observe("browser_goto", {"url": "https://a"}, FORBIDDEN)
    # A different route is a genuinely new attempt and must stay visible.
    assert not guard.is_suppressed("browser_goto", {"url": "https://b"})
    assert not guard.observe("browser_goto", {"url": "https://b"}, FORBIDDEN).tripped


def test_success_payload_never_counts_as_failure() -> None:
    guard = RepeatFailureGuard(threshold=2)
    args = {"path": "x.py"}
    for _ in range(5):
        assert not guard.observe("sandbox_fs", args, {"path": "/sandbox/tmp/run_a/x.py"}).tripped
    assert guard.summary() == []


def test_summary_lists_blocked_routes() -> None:
    guard = RepeatFailureGuard(threshold=2)
    guard.observe("mail_wait_verification", {"address": "a@b.c"}, {"error": "timeout", "error_kind": "retryable"})
    guard.observe("mail_wait_verification", {"address": "a@b.c"}, {"error": "timeout", "error_kind": "retryable"})
    rows = guard.summary()
    assert rows[0]["tool"] == "mail_wait_verification"
    assert rows[0]["suppressed"] is True
    assert list(guard.blocked_routes()) == [{"tool": "mail_wait_verification", "kind": "retryable", "count": 2}]


def test_window_expiry_starts_a_fresh_count() -> None:
    guard = RepeatFailureGuard(threshold=2, window_sec=60)
    args = {"url": "https://x"}
    guard.observe("browser_goto", args, FORBIDDEN)
    # Pretend the first failure is ancient.
    record = next(iter(guard._records.values()))
    record.last_at -= 120
    assert not guard.observe("browser_goto", args, FORBIDDEN).tripped
    assert guard.repeat_count("browser_goto", args) == 1


def test_suppression_expires_even_without_an_intervening_observe() -> None:
    guard = RepeatFailureGuard(threshold=2, window_sec=60)
    args = {"url": "https://x"}
    for _ in range(2):
        guard.observe("browser_goto", args, FORBIDDEN)
    record = next(iter(guard._records.values()))
    record.last_at -= 120
    assert not guard.is_suppressed("browser_goto", args)
    assert guard.repeat_count("browser_goto", args) == 0
    assert guard.summary() == []


def test_threshold_is_clamped_to_at_least_two() -> None:
    guard = RepeatFailureGuard(threshold=0)
    assert guard.threshold == 2
    args = {"url": "https://x"}
    assert not guard.observe("browser_goto", args, FORBIDDEN).tripped
    assert guard.observe("browser_goto", args, FORBIDDEN).tripped

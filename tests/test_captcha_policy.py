import json
from pathlib import Path

from host.captcha_policy import (
    MAX_CONSECUTIVE_FAILURES,
    CaptchaPolicy,
    classify_kind,
    normalize_site,
    site_key,
)


def test_normalize_site_strips_scheme_port_and_www() -> None:
    assert normalize_site("https://www.Example.com/login?x=1") == "example.com"
    assert normalize_site("example.com:8443") == "example.com"
    assert normalize_site("  EXAMPLE.com.  ") == "example.com"
    assert normalize_site("http://[::1]:8080/x") == ""
    assert normalize_site("") == ""
    assert normalize_site("not a host!") == ""


def test_site_key_includes_sitekey() -> None:
    assert site_key("https://example.com", "") == "example.com"
    assert site_key("https://example.com", "0xAAA_bbb") == "example.com|0xAAA_bbb"
    assert site_key("https://example.com", "!!bad key!!") == "example.com|badkey"


def test_classify_kind_covers_every_driver_kind() -> None:
    assert classify_kind("") == "none"
    assert classify_kind("none") == "none"
    assert classify_kind("recaptcha_anchor") == "direct"
    assert classify_kind("hcaptcha") == "direct"
    assert classify_kind("turnstile") == "direct"
    assert classify_kind("recaptcha_bframe") == "grid"
    assert classify_kind("slider") == "text"
    assert classify_kind("interstitial") == "challenge"
    assert classify_kind("something_new") == "unknown"


def test_probe_kind_always_wins() -> None:
    policy = CaptchaPolicy()
    policy.record_success("example.com", kind="turnstile")
    decision = policy.decide("example.com", probe_kind="recaptcha_bframe")
    assert decision.path == "grid"
    assert decision.source == "probe"
    assert decision.confidence == 1.0


def test_no_history_returns_unknown() -> None:
    policy = CaptchaPolicy()
    decision = policy.decide("https://fresh.example")
    assert decision.path == "unknown"
    assert decision.source == "default"
    assert decision.confidence == 0.0


def test_success_then_decide_returns_remembered_path() -> None:
    policy = CaptchaPolicy()
    policy.record_success("example.com", sitekey="sk1", kind="recaptcha_bframe")
    decision = policy.decide("https://example.com/path", sitekey="sk1")
    assert decision.path == "grid"
    assert decision.source == "history"
    assert decision.confidence > 0.5


def test_consecutive_failures_demote_to_unknown() -> None:
    policy = CaptchaPolicy()
    policy.record_success("example.com", kind="hcaptcha")
    for _ in range(MAX_CONSECUTIVE_FAILURES):
        policy.record_failure("example.com", kind="hcaptcha")
    decision = policy.decide("example.com")
    assert decision.path == "unknown"
    assert "failure" in decision.note


def test_stale_history_expires() -> None:
    clock = {"now": 1_000_000.0}
    policy = CaptchaPolicy(ttl_seconds=3600, now=lambda: clock["now"])
    policy.record_success("example.com", kind="turnstile")
    assert policy.decide("example.com").path == "direct"
    clock["now"] += 3601
    decision = policy.decide("example.com")
    assert decision.path == "unknown"
    assert "expired" in decision.note


def test_persists_across_instances(tmp_path: Path) -> None:
    store = tmp_path / "captcha_policy.json"
    first = CaptchaPolicy(store)
    first.record_success("example.com", kind="recaptcha_bframe")
    assert store.exists()

    second = CaptchaPolicy(store)
    decision = second.decide("example.com")
    assert decision.path == "grid"
    assert decision.source == "history"


def test_corrupt_store_degrades_to_unknown(tmp_path: Path) -> None:
    store = tmp_path / "captcha_policy.json"
    store.write_text("{not json", encoding="utf-8")
    policy = CaptchaPolicy(store)
    assert policy.decide("example.com").path == "unknown"
    # A write after a corrupt read repairs the file.
    policy.record_success("example.com", kind="turnstile")
    assert json.loads(store.read_text(encoding="utf-8"))["sites"]["example.com"]["path_hint"] == "direct"


def test_forget_removes_memory(tmp_path: Path) -> None:
    store = tmp_path / "captcha_policy.json"
    policy = CaptchaPolicy(store)
    policy.record_success("example.com", sitekey="sk", kind="turnstile")
    assert policy.forget("example.com", sitekey="sk") is True
    assert policy.decide("example.com", sitekey="sk").path == "unknown"
    assert policy.forget("example.com", sitekey="sk") is False


def test_snapshot_orders_by_recency(tmp_path: Path) -> None:
    clock = {"now": 1_000_000.0}
    policy = CaptchaPolicy(tmp_path / "p.json", now=lambda: clock["now"])
    policy.record_success("old.example", kind="turnstile")
    clock["now"] += 10
    policy.record_success("new.example", kind="hcaptcha")
    snap = policy.snapshot()
    assert [row["site"] for row in snap] == ["new.example", "old.example"]

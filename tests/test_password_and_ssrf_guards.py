"""Tracked unit tests for password generation policies and proxy gateway SSRF guards."""

from __future__ import annotations

import pytest

from gateway.proxy_pool_server import is_ssrf_blocked_host, is_ssrf_blocked_ip
from host.password_gen import (
    AMBIGUOUS,
    PasswordGenerationError,
    check_password_policy,
    generate_password,
)


@pytest.mark.parametrize(("complexity", "length"), [("low", 10), ("medium", 14), ("high", 18), ("paranoid", 24)])
def test_password_generate_presets_honor_length_and_classes(complexity: str, length: int) -> None:
    result = generate_password(complexity=complexity)
    password = result["password"]
    assert len(password) == length
    assert any(ch.isupper() for ch in password)
    assert any(ch.islower() for ch in password)
    assert any(ch.isdigit() for ch in password)
    if complexity != "low":
        assert any(not ch.isalnum() for ch in password)
    assert check_password_policy(
        password, min_length=length, require_upper=True, require_lower=True, require_digit=True
    ) == []


def test_password_generate_template_is_positional() -> None:
    result = generate_password(complexity="custom", length=8, template="Aa99!!!!")
    password = result["password"]
    assert password[0].isupper() and password[1].islower()
    assert password[2].isdigit() and password[3].isdigit()
    assert all(not ch.isalnum() for ch in password[4:])


def test_password_generate_excludes_ambiguous_and_dedupes_count() -> None:
    result = generate_password(complexity="high", count=5, exclude_ambiguous=True, exclude_chars="\\'\"")
    passwords = result["passwords"]
    assert len(set(passwords)) == 5
    for password in passwords:
        assert not (set(password) & set(AMBIGUOUS))
        assert not (set(password) & set("\\'\""))


def test_password_generate_rejects_impossible_constraints() -> None:
    with pytest.raises(PasswordGenerationError):
        generate_password(complexity="low", length=3)
    with pytest.raises(PasswordGenerationError):
        generate_password(complexity="low", template="abc")
    with pytest.raises(PasswordGenerationError):
        generate_password(complexity="low", length=8, require_digit=True, exclude_chars="0123456789")
    with pytest.raises(PasswordGenerationError):
        generate_password(
            complexity="custom",
            require_upper=False,
            require_lower=False,
            require_digit=False,
            require_symbol=False,
        )


def test_ssrf_guard_blocks_internal_hosts_and_private_ips() -> None:
    for blocked_host in ("localhost", "127.0.0.1", "metadata.google.internal", "169.254.169.254", "sandbox"):
        assert is_ssrf_blocked_host(blocked_host), f"expected {blocked_host} to be SSRF-blocked"
    for blocked_ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "::1"):
        assert is_ssrf_blocked_ip(blocked_ip), f"expected {blocked_ip} to be SSRF-blocked"
    assert not is_ssrf_blocked_host("api.github.com")
    assert not is_ssrf_blocked_ip("1.1.1.1")

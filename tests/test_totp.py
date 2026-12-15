"""Tests for RFC 6238 TOTP parsing, code generation, and secret-safe validation."""

from __future__ import annotations

import base64
import urllib.parse

import pytest

from host.totp import TotpConfig, generate_totp, parse_totp_input

# RFC 6238 Appendix B official ASCII test seeds:
# - SHA1:   20 bytes ("12345678901234567890")
# - SHA256: 32 bytes ("12345678901234567890123456789012")
# - SHA512: 64 bytes ("1234567890123456789012345678901234567890123456789012345678901234")
RFC6238_SEED_SHA1 = base64.b32encode(b"12345678901234567890").decode("ascii")
RFC6238_SEED_SHA256 = base64.b32encode(b"12345678901234567890123456789012").decode("ascii")
RFC6238_SEED_SHA512 = base64.b32encode(
    b"1234567890123456789012345678901234567890123456789012345678901234"
).decode("ascii")


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ],
)
def test_rfc6238_sha1_vectors(timestamp: int, expected: str) -> None:
    cfg = TotpConfig(secret_b32=RFC6238_SEED_SHA1, digits=8, period=30, algorithm="SHA1")
    result = generate_totp(cfg, now=timestamp)
    assert result["code"] == expected
    assert result["digits"] == 8
    assert result["period"] == 30
    assert result["algorithm"] == "SHA1"


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "46119246"),
        (1111111109, "68084774"),
        (1111111111, "67062674"),
        (1234567890, "91819424"),
        (2000000000, "90698825"),
        (20000000000, "77737706"),
    ],
)
def test_rfc6238_sha256_vectors(timestamp: int, expected: str) -> None:
    cfg = TotpConfig(secret_b32=RFC6238_SEED_SHA256, digits=8, period=30, algorithm="SHA256")
    result = generate_totp(cfg, now=timestamp)
    assert result["code"] == expected
    assert result["digits"] == 8
    assert result["period"] == 30
    assert result["algorithm"] == "SHA256"


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "90693936"),
        (1111111109, "25091201"),
        (1111111111, "99943326"),
        (1234567890, "93441116"),
        (2000000000, "38618901"),
        (20000000000, "47863826"),
    ],
)
def test_rfc6238_sha512_vectors(timestamp: int, expected: str) -> None:
    cfg = TotpConfig(secret_b32=RFC6238_SEED_SHA512, digits=8, period=30, algorithm="SHA512")
    result = generate_totp(cfg, now=timestamp)
    assert result["code"] == expected
    assert result["digits"] == 8
    assert result["period"] == 30
    assert result["algorithm"] == "SHA512"


def test_rfc6238_six_digit_truncation_from_raw_secret() -> None:
    # 6-digit code is the last 6 digits of the 8-digit RFC 6238 vector.
    result = generate_totp(RFC6238_SEED_SHA1, now=1111111109)
    assert result["code"] == "081804"
    assert result["digits"] == 6
    assert result["period"] == 30
    assert result["algorithm"] == "SHA1"


def test_raw_base32_normalization_spaces_hyphens_lowercase_and_unpadded() -> None:
    # 11-byte key encodes to 18 unpadded Base32 chars (needs 6 '=' pad chars).
    raw_bytes = b"0123456789A"
    canonical = base64.b32encode(raw_bytes).decode("ascii")
    unpadded = canonical.rstrip("=")
    assert len(unpadded) == 18

    messy = f"  {unpadded[:4].lower()}-{unpadded[4:8].lower()} {unpadded[8:12].lower()}\t{unpadded[12:].lower()}  "
    cfg = parse_totp_input(messy)

    assert cfg.secret_b32 == canonical
    assert cfg.digits == 6
    assert cfg.period == 30
    assert cfg.algorithm == "SHA1"
    assert cfg.issuer == ""
    assert cfg.label == ""
    assert generate_totp(messy, now=1234567890)["code"] == generate_totp(canonical, now=1234567890)["code"]


def test_otpauth_totp_uri_parsing_full_and_defaults() -> None:
    unpadded_sha256 = RFC6238_SEED_SHA256.rstrip("=")
    uri = (
        f"otpauth://totp/{urllib.parse.quote('Example Corp:alice@example.com')}"
        f"?secret={unpadded_sha256.lower()}&issuer=Example%20Corp&digits=8&period=30&algorithm=sha256"
    )
    cfg = parse_totp_input(uri)
    assert cfg.secret_b32 == RFC6238_SEED_SHA256
    assert cfg.digits == 8
    assert cfg.period == 30
    assert cfg.algorithm == "SHA256"
    assert cfg.issuer == "Example Corp"
    assert cfg.label == "Example Corp:alice@example.com"

    result = generate_totp(uri, now=1234567890)
    assert result["code"] == "91819424"
    assert result["expires_at"] == (1234567890 // 30 + 1) * 30

    # Minimal URI defaults and issuer inferred from label prefix.
    minimal = f"otpauth://totp/GitHub:octocat?secret={RFC6238_SEED_SHA1}"
    cfg_min = parse_totp_input(minimal)
    assert cfg_min.digits == 6
    assert cfg_min.period == 30
    assert cfg_min.algorithm == "SHA1"
    assert cfg_min.issuer == "GitHub"
    assert cfg_min.label == "GitHub:octocat"


def test_repr_hides_secret() -> None:
    cfg = parse_totp_input(RFC6238_SEED_SHA1)
    assert RFC6238_SEED_SHA1 not in repr(cfg)


@pytest.mark.parametrize(
    ("bad_input", "sensitive_token"),
    [
        # HOTP rejected
        (f"otpauth://hotp/Test?secret={RFC6238_SEED_SHA1}&counter=0", RFC6238_SEED_SHA1),
        # Non-otpauth scheme rejected
        (f"https://example.com/totp?secret={RFC6238_SEED_SHA1}", RFC6238_SEED_SHA1),
        # Unknown otpauth type
        (f"otpauth://motp/Test?secret={RFC6238_SEED_SHA1}", RFC6238_SEED_SHA1),
        # Malformed IPv6 URI in urlsplit
        ("otpauth://[bad?secret=SENSITIVESECRET9999", "SENSITIVESECRET9999"),
        # Missing secret param
        ("otpauth://totp/Test?issuer=AcmeSecretLeakCheck", "AcmeSecretLeakCheck"),
        # Bad Base32 characters (0, 1, 8, 9 are outside RFC 4648 Base32)
        ("JBSWY3DP0189BADSECRET", "BADSECRET"),
        # Invalid internal padding
        ("JBSW=Y3DPEHPK3PXPLEAK", "LEAK"),
        # Invalid padding length
        ("GEZDGNBVGY3TQOJQGE=", "GEZDGNBVGY3TQOJQGE"),
        # Invalid unpadded length (mod 8 == 1)
        ("GEZDGNBVGY3TQOJQG", "GEZDGNBVGY3TQOJQG"),
        # Short secret (< 10 bytes / 80 bits): 9 bytes -> 15 base32 chars + '='
        (base64.b32encode(b"123456789").decode("ascii"), base64.b32encode(b"123456789").decode("ascii").rstrip("=")),
        # Bad digits
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&digits=7", RFC6238_SEED_SHA1),
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&digits=abc", RFC6238_SEED_SHA1),
        # Bad period (below 15 and above 120)
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&period=14", RFC6238_SEED_SHA1),
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&period=121", RFC6238_SEED_SHA1),
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&period=thirty", RFC6238_SEED_SHA1),
        # Bad algorithm
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&algorithm=MD5", RFC6238_SEED_SHA1),
        (f"otpauth://totp/Test?secret={RFC6238_SEED_SHA1}&algorithm=SHA384", RFC6238_SEED_SHA1),
        # Empty / whitespace
        ("   ", "nonempty"),
    ],
)
def test_invalid_inputs_rejected_without_leaking_secret(bad_input: str, sensitive_token: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_totp_input(bad_input)

    msg = str(exc_info.value)
    assert msg
    assert sensitive_token not in msg
    if bad_input.strip():
        assert bad_input.strip() not in msg


def test_direct_totp_config_validation_also_hides_secret() -> None:
    short = base64.b32encode(b"123456789").decode("ascii")
    with pytest.raises(ValueError) as exc_info:
        TotpConfig(secret_b32=short)
    assert short not in str(exc_info.value)

    with pytest.raises(ValueError):
        TotpConfig(secret_b32=RFC6238_SEED_SHA1, digits=7)
    with pytest.raises(ValueError):
        TotpConfig(secret_b32=RFC6238_SEED_SHA1, period=10)
    with pytest.raises(ValueError):
        TotpConfig(secret_b32=RFC6238_SEED_SHA1, period=125)
    with pytest.raises(ValueError):
        TotpConfig(secret_b32=RFC6238_SEED_SHA1, algorithm="MD5")


@pytest.mark.parametrize(
    ("period", "now", "expected_remaining", "expected_expires_at"),
    [
        (30, 0.0, 30, 30),
        (30, 0.9, 30, 30),
        (30, 1.0, 29, 30),
        (30, 29.0, 1, 30),
        (30, 29.999, 1, 30),
        (30, 30.0, 30, 60),
        (30, 59.0, 1, 60),
        (30, 60.0, 30, 90),
        (15, 14.9, 1, 15),
        (15, 15.0, 15, 30),
        (120, 119.5, 1, 120),
        (120, 120.0, 120, 240),
    ],
)
def test_remaining_seconds_and_expires_at_boundaries(
    period: int,
    now: float,
    expected_remaining: int,
    expected_expires_at: int,
) -> None:
    cfg = TotpConfig(secret_b32=RFC6238_SEED_SHA1, period=period)
    result = generate_totp(cfg, now=now)
    assert result["remaining_seconds"] == expected_remaining
    assert result["expires_at"] == expected_expires_at
    assert result["period"] == period
    assert len(result["code"]) == 6
    assert result["code"].isdigit()


def test_generate_totp_default_now_and_invalid_now() -> None:
    result = generate_totp(RFC6238_SEED_SHA1)
    assert len(result["code"]) == 6
    assert 1 <= result["remaining_seconds"] <= 30
    assert result["expires_at"] > 0

    with pytest.raises(ValueError):
        generate_totp(RFC6238_SEED_SHA1, now=-1)
    with pytest.raises(ValueError):
        generate_totp(RFC6238_SEED_SHA1, now=float("nan"))
    with pytest.raises(ValueError):
        generate_totp(RFC6238_SEED_SHA1, now=float("inf"))

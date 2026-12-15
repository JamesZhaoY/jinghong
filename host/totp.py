"""RFC 6238 Time-Based One-Time Password (TOTP) parser and generator.

Pure Python standard library implementation with strict Base32 / otpauth://
validation and secret-safe error reporting (raw secrets are never echoed in
exception messages or repr output).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import struct
import time
from typing import Any
import urllib.parse

ALLOWED_DIGITS = frozenset({6, 8})
MIN_PERIOD = 15
MAX_PERIOD = 120
ALLOWED_ALGORITHMS = frozenset({"SHA1", "SHA256", "SHA512"})
MIN_SECRET_BYTES = 10  # 80 bits minimum per RFC 4226 / RFC 6238

_BASE32_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
_INVALID_UNPADDED_MOD8 = frozenset({1, 3, 6})
_DIGEST_CONSTRUCTORS = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}

__all__ = [
    "ALLOWED_ALGORITHMS",
    "ALLOWED_DIGITS",
    "MAX_PERIOD",
    "MIN_PERIOD",
    "MIN_SECRET_BYTES",
    "TotpConfig",
    "generate_totp",
    "parse_totp_input",
]


def _normalize_and_decode_secret(raw_secret: str) -> tuple[str, bytes]:
    """Validate and canonicalize a Base32 secret without echoing it on error."""
    if not isinstance(raw_secret, str):
        raise ValueError("TOTP secret must be a string")

    cleaned = "".join(raw_secret.split()).replace("-", "").upper()
    if not cleaned:
        raise ValueError("TOTP secret cannot be empty")

    if "=" in cleaned:
        body = cleaned.rstrip("=")
        if not body:
            raise ValueError("TOTP secret cannot be empty")
        if "=" in body:
            raise ValueError("TOTP secret contains invalid Base32 padding")
        if len(cleaned) % 8 != 0:
            raise ValueError("TOTP secret has invalid Base32 padding length")
        padded = cleaned
    else:
        body = cleaned
        rem = len(body) % 8
        if rem in _INVALID_UNPADDED_MOD8:
            raise ValueError("TOTP secret has invalid Base32 length")
        pad_len = (8 - rem) % 8
        padded = body + ("=" * pad_len)

    if not all(ch in _BASE32_ALPHABET for ch in body):
        raise ValueError("TOTP secret contains invalid Base32 characters")

    try:
        key_bytes = base64.b32decode(padded.encode("ascii"), casefold=False)
    except ValueError:
        raise ValueError("TOTP secret is not valid Base32") from None

    if len(key_bytes) < MIN_SECRET_BYTES:
        raise ValueError(
            f"TOTP secret is too short; decoded key must be at least {MIN_SECRET_BYTES} bytes (80 bits)"
        )

    return padded, key_bytes


def _validate_digits(digits: int) -> int:
    if isinstance(digits, bool) or not isinstance(digits, int) or digits not in ALLOWED_DIGITS:
        raise ValueError("Invalid TOTP digits; must be 6 or 8")
    return digits


def _validate_period(period: int) -> int:
    if isinstance(period, bool) or not isinstance(period, int) or period < MIN_PERIOD or period > MAX_PERIOD:
        raise ValueError(f"Invalid TOTP period; must be between {MIN_PERIOD} and {MAX_PERIOD} seconds")
    return period


def _validate_algorithm(algorithm: str) -> str:
    if not isinstance(algorithm, str):
        raise ValueError("Invalid TOTP algorithm; must be SHA1, SHA256, or SHA512")
    normalized = algorithm.strip().upper()
    if normalized not in ALLOWED_ALGORITHMS:
        raise ValueError("Invalid TOTP algorithm; must be SHA1, SHA256, or SHA512")
    return normalized


def _parse_int_param(raw_value: str, field_name: str) -> int:
    stripped = raw_value.strip()
    if not stripped:
        raise ValueError(f"Invalid TOTP {field_name}; expected an integer")
    try:
        return int(stripped, 10)
    except ValueError:
        raise ValueError(f"Invalid TOTP {field_name}; expected an integer") from None


@dataclass(frozen=True)
class TotpConfig:
    """Validated TOTP configuration."""

    secret_b32: str = field(repr=False)
    digits: int = 6
    period: int = 30
    algorithm: str = "SHA1"
    issuer: str = ""
    label: str = ""

    def __post_init__(self) -> None:
        canonical_b32, _ = _normalize_and_decode_secret(self.secret_b32)
        digits = _validate_digits(self.digits)
        period = _validate_period(self.period)
        algorithm = _validate_algorithm(self.algorithm)
        object.__setattr__(self, "secret_b32", canonical_b32)
        object.__setattr__(self, "digits", digits)
        object.__setattr__(self, "period", period)
        object.__setattr__(self, "algorithm", algorithm)
        object.__setattr__(self, "issuer", str(self.issuer or "").strip())
        object.__setattr__(self, "label", str(self.label or "").strip())


def parse_totp_input(raw: str) -> TotpConfig:
    """Parse either an ``otpauth://totp/...`` URI or a raw Base32 secret.

    Raises ``ValueError`` with secret-free messages on invalid input.
    """
    if not isinstance(raw, str):
        raise ValueError("TOTP input must be a string")

    text = raw.strip()
    if not text:
        raise ValueError("TOTP input cannot be empty")

    lowered = text.lower()
    if "://" in text or lowered.startswith("otpauth:"):
        try:
            parsed = urllib.parse.urlsplit(text)
        except ValueError:
            raise ValueError("Invalid otpauth URI") from None
        if parsed.scheme != "otpauth":
            raise ValueError("Unsupported URI scheme; expected otpauth://totp/...")

        otp_type = parsed.netloc.strip().lower()
        if otp_type == "hotp":
            raise ValueError("HOTP is not supported; only otpauth://totp/ URIs are accepted")
        if otp_type != "totp":
            raise ValueError("Unsupported otpauth type; only otpauth://totp/ URIs are accepted")

        raw_params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        params = {k.lower(): v for k, v in raw_params.items()}

        secret_values = params.get("secret")
        if not secret_values or not secret_values[0].strip():
            raise ValueError("otpauth URI is missing required 'secret' parameter")
        canonical_b32, _ = _normalize_and_decode_secret(secret_values[0])

        digits = 6
        if "digits" in params:
            digits = _validate_digits(_parse_int_param(params["digits"][0], "digits"))

        period = 30
        if "period" in params:
            period = _validate_period(_parse_int_param(params["period"][0], "period"))

        algorithm = "SHA1"
        if "algorithm" in params:
            algorithm = _validate_algorithm(params["algorithm"][0])

        label = urllib.parse.unquote(parsed.path.lstrip("/")).strip()
        issuer = params["issuer"][0].strip() if "issuer" in params and params["issuer"] else ""
        if not issuer and ":" in label:
            issuer = label.split(":", 1)[0].strip()

        return TotpConfig(
            secret_b32=canonical_b32,
            digits=digits,
            period=period,
            algorithm=algorithm,
            issuer=issuer,
            label=label,
        )

    canonical_b32, _ = _normalize_and_decode_secret(text)
    return TotpConfig(secret_b32=canonical_b32)


def generate_totp(raw_or_cfg: str | TotpConfig, *, now: float | None = None) -> dict[str, Any]:
    """Compute an RFC 6238 TOTP code and metadata for the given secret or config."""
    if isinstance(raw_or_cfg, TotpConfig):
        cfg = raw_or_cfg
    elif isinstance(raw_or_cfg, str):
        cfg = parse_totp_input(raw_or_cfg)
    else:
        raise TypeError("Expected a TOTP secret string, otpauth URI, or TotpConfig")

    _, key_bytes = _normalize_and_decode_secret(cfg.secret_b32)

    ts = time.time() if now is None else float(now)
    if ts != ts or ts == float("inf") or ts == float("-inf") or ts < 0:
        raise ValueError("Timestamp 'now' must be a non-negative finite number")

    now_int = int(ts)
    counter = now_int // cfg.period
    remaining_seconds = cfg.period - (now_int % cfg.period)
    expires_at = (counter + 1) * cfg.period

    counter_bytes = struct.pack(">Q", counter)
    digest_fn = _DIGEST_CONSTRUCTORS[cfg.algorithm]
    digest = hmac.new(key_bytes, counter_bytes, digest_fn).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    otp = truncated % (10 ** cfg.digits)
    code = f"{otp:0{cfg.digits}d}"

    return {
        "code": code,
        "remaining_seconds": remaining_seconds,
        "period": cfg.period,
        "digits": cfg.digits,
        "algorithm": cfg.algorithm,
        "expires_at": expires_at,
    }

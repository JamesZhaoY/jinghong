"""Structured bank card validation, masking, serialization, and redaction helpers.

Pure stdlib module for `kind='bank_card'` vault entries:
- Card numbers (PAN) are validated (12-19 ASCII digits), encrypted at rest inside
  `secret_enc`, and displayed strictly in masked form (`4111 •••• •••• 1234`).
- Expiry dates are normalized to `MM/YY` and exposed in plaintext metadata.
- CVV / CVC security codes (3-4 ASCII digits) are encrypted at rest, never
  stored in metadata, and hidden by default in the UI.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_SEP_RE = re.compile(r"[\s\u00a0-]+")
_EXPIRY_SEP_RE = re.compile(r"^(\d{1,4})\s*[/\-\.\s]\s*(\d{1,4})$")


@dataclass(frozen=True)
class BankCardData:
    card_number: str
    expiry: str
    cvv: str
    masked_number: str
    formatted_number: str
    last4: str
    brand: str


def normalize_card_number(raw: str) -> str:
    """Strip formatting separators and validate a 12-19 ASCII digit card number."""
    cleaned = _SEP_RE.sub("", str(raw or "").strip())
    if not cleaned:
        raise ValueError("银行卡号不能为空")
    if not (cleaned.isascii() and cleaned.isdigit()):
        raise ValueError("银行卡号仅支持数字（可包含空格或短横线分隔）")
    if not (12 <= len(cleaned) <= 19):
        raise ValueError("银行卡号须为 12–19 位数字")
    return cleaned


def detect_card_brand(digits: str) -> str:
    """Infer common card network name from leading IIN/BIN digits (non-sensitive)."""
    d = str(digits or "")
    if not d:
        return ""
    if d.startswith("4"):
        return "Visa"
    if len(d) >= 2 and d[:2] in ("34", "37"):
        return "Amex"
    if d.startswith("62"):
        return "UnionPay"
    if len(d) >= 2 and d[:2].isascii() and d[:2].isdigit() and 51 <= int(d[:2]) <= 55:
        return "Mastercard"
    if len(d) >= 4 and d[:4].isdigit() and 2221 <= int(d[:4]) <= 2720:
        return "Mastercard"
    if len(d) >= 4 and d[:4].isdigit() and 3528 <= int(d[:4]) <= 3589:
        return "JCB"
    if d.startswith("6011") or d.startswith("65") or (len(d) >= 3 and d[:3].isdigit() and 644 <= int(d[:3]) <= 649):
        return "Discover"
    return ""


def format_card_number(raw: str) -> str:
    """Format a normalized PAN into readable groups (4-6-5 for 15-digit Amex, else 4-digit chunks)."""
    d = _SEP_RE.sub("", str(raw or "").strip())
    if len(d) == 15 and d[:2] in ("34", "37"):
        return f"{d[:4]} {d[4:10]} {d[10:]}"
    return " ".join(d[i : i + 4] for i in range(0, len(d), 4))


def mask_card_number(raw: str) -> str:
    """Mask card number preserving only first 4 and last 4 digits (e.g. `4111 •••• •••• 1234`)."""
    d = _SEP_RE.sub("", str(raw or "").strip())
    if not (d.isascii() and d.isdigit()) or len(d) < 8:
        return "•••• ••••"
    mid_len = len(d) - 8
    if mid_len <= 0:
        return f"{d[:2]}••••{d[-2:]}"
    mid_chunks = ["•" * min(4, mid_len - i) for i in range(0, mid_len, 4)]
    return f"{d[:4]} {' '.join(mid_chunks)} {d[-4:]}"


def normalize_card_expiry(raw: str) -> str:
    """Normalize common card expiry formats (`MM/YY`, `MM/YYYY`, `YYYY-MM`, `MMYY`) to `MM/YY`."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("有效日期不能为空，请使用 MM/YY（例如 08/28）")
    if not text.isascii():
        raise ValueError("有效日期仅支持数字与分隔符（例如 08/28）")

    month: int | None = None
    year_2: int | None = None

    m = _EXPIRY_SEP_RE.fullmatch(text)
    if m:
        left, right = m.group(1), m.group(2)
        if len(left) == 4 and len(right) in (1, 2):
            # ISO style: YYYY-MM / YYYY/MM
            yyyy = int(left)
            if not (2000 <= yyyy <= 2099):
                raise ValueError("有效日期年份须在 2000–2099 之间")
            month = int(right)
            year_2 = yyyy % 100
        elif len(left) in (1, 2) and len(right) in (2, 4):
            month = int(left)
            if len(right) == 4:
                yyyy = int(right)
                if not (2000 <= yyyy <= 2099):
                    raise ValueError("有效日期年份须在 2000–2099 之间")
                year_2 = yyyy % 100
            else:
                year_2 = int(right)
        else:
            raise ValueError("有效日期格式无效，请使用 MM/YY（例如 08/28）")
    elif text.isdigit() and len(text) == 4:
        month = int(text[:2])
        year_2 = int(text[2:])
    elif text.isdigit() and len(text) == 6:
        if 2000 <= int(text[:4]) <= 2099:
            year_2 = int(text[:4]) % 100
            month = int(text[4:])
        elif 2000 <= int(text[2:]) <= 2099:
            month = int(text[:2])
            year_2 = int(text[2:]) % 100
        else:
            raise ValueError("有效日期格式无效，请使用 MM/YY（例如 08/28）")
    else:
        raise ValueError("有效日期格式无效，请使用 MM/YY（例如 08/28）")

    if month is None or year_2 is None or not (1 <= month <= 12) or not (0 <= year_2 <= 99):
        raise ValueError("有效日期月份须在 01–12 之间（例如 08/28）")
    return f"{month:02d}/{year_2:02d}"


def normalize_card_cvv(raw: str, *, required: bool = True) -> str:
    """Validate a 3-4 ASCII digit CVV/CVC security code."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        if required:
            raise ValueError("CVV 安全码不能为空（3–4 位数字）")
        return ""
    if not (cleaned.isascii() and cleaned.isdigit() and 3 <= len(cleaned) <= 4):
        raise ValueError("CVV 安全码须为 3–4 位数字")
    return cleaned


def build_bank_card_data(
    *,
    card_number: str,
    expiry: str,
    cvv: str,
    require_cvv: bool = True,
) -> BankCardData:
    num = normalize_card_number(card_number)
    exp = normalize_card_expiry(expiry)
    sec_code = normalize_card_cvv(cvv, required=require_cvv)
    return BankCardData(
        card_number=num,
        expiry=exp,
        cvv=sec_code,
        masked_number=mask_card_number(num),
        formatted_number=format_card_number(num),
        last4=num[-4:],
        brand=detect_card_brand(num),
    )


def serialize_bank_card_secret(
    *,
    card_number: str,
    expiry: str,
    cvv: str,
    require_cvv: bool = True,
) -> tuple[str, BankCardData]:
    """Validate and serialize a bank card secret payload for encrypted-at-rest storage."""
    card = build_bank_card_data(
        card_number=card_number,
        expiry=expiry,
        cvv=cvv,
        require_cvv=require_cvv,
    )
    encoded = json.dumps(
        {
            "v": 1,
            "card_number": card.card_number,
            "expiry": card.expiry,
            "cvv": card.cvv,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return encoded, card


def parse_bank_card_secret(raw: str, *, require_cvv: bool = True) -> BankCardData:
    """Parse a JSON bank card secret string and return validated `BankCardData`."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("银行卡凭据缺少卡号、有效日期和 CVV")
    try:
        obj = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("银行卡凭据格式无效，需提供卡号、有效日期和 CVV") from exc
    if not isinstance(obj, dict):
        raise ValueError("银行卡凭据格式无效，需为包含卡号、有效日期与 CVV 的对象")
    raw_num = str(
        obj.get("card_number")
        or obj.get("number")
        or obj.get("pan")
        or ""
    )
    raw_exp = str(
        obj.get("expiry")
        or obj.get("card_expiry")
        or obj.get("exp")
        or obj.get("expiry_date")
        or obj.get("valid_thru")
        or ""
    )
    raw_cvv = str(
        obj.get("cvv")
        or obj.get("card_cvv")
        or obj.get("cvc")
        or obj.get("security_code")
        or ""
    )
    return build_bank_card_data(
        card_number=raw_num,
        expiry=raw_exp,
        cvv=raw_cvv,
        require_cvv=require_cvv,
    )


def build_bank_card_info(card: BankCardData) -> dict[str, Any]:
    """Return strictly non-sensitive display metadata safe for un-revealed responses."""
    return {
        "masked_number": card.masked_number,
        "last4": card.last4,
        "expiry": card.expiry,
        "brand": card.brand,
        "has_cvv": bool(card.cvv),
    }


def mask_bank_card_summary(raw: str) -> str:
    """Safe display summary for proposals/previews: masked PAN, plaintext expiry, hidden CVV."""
    try:
        card = parse_bank_card_secret(raw, require_cvv=False)
    except ValueError:
        return "•••• •••• •••• ••••"
    cvv_part = "CVV •••" if card.cvv else "CVV —"
    return f"{card.masked_number} · {card.expiry} · {cvv_part}"


def passes_luhn(digits: str) -> bool:
    """Standard Luhn mod-10 checksum for 13-19 ASCII digit candidate PANs."""
    if not (digits.isascii() and digits.isdigit() and 13 <= len(digits) <= 19):
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        val = ord(ch) - 48
        if idx % 2 == 1:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


def extract_bank_card_redact_variants(raw: str) -> list[str]:
    """Extract raw/spaced/hyphenated PAN variants from a bank card JSON secret or bare PAN string.

    Deliberately excludes short CVV codes (3-4 digits) and `MM/YY` expiry dates so
    legitimate numbers/dates in transcripts are never falsely replaced.
    """
    text = str(raw or "").strip()
    if not text:
        return []
    raw_num = ""
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
        except (TypeError, ValueError):
            return []
        if not isinstance(obj, dict):
            return []
        raw_num = str(obj.get("card_number") or obj.get("number") or obj.get("pan") or "").strip()
    else:
        # Also handle bare PAN strings (strictly ASCII digits + whitespace/NBSP/hyphen separators)
        if all((ch.isascii() and ch.isdigit()) or ch in " \t-\u00a0" for ch in text):
            raw_num = text
    digits = _SEP_RE.sub("", raw_num)
    if not (digits.isascii() and digits.isdigit() and 12 <= len(digits) <= 19):
        return []
    chunks4 = [digits[i : i + 4] for i in range(0, len(digits), 4)]
    candidates = [
        raw_num,
        digits,
        format_card_number(digits),
        " ".join(chunks4),
        "-".join(chunks4),
    ]
    if len(digits) == 15 and digits[:2] in ("34", "37"):
        candidates.append(f"{digits[:4]}-{digits[4:10]}-{digits[10:]}")
    out: list[str] = []
    for cand in candidates:
        if cand and cand not in out:
            out.append(cand)
    return out

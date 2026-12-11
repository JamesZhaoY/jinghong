"""Deterministic password generator shared by every sign-up / credential flow.

Single source of truth for password creation: complexity presets, length bounds,
format templates, ambiguity filtering and uniqueness checks all live here so the
agent tool, batch scripts and future callers produce consistent credentials.
"""

from __future__ import annotations

import re
import secrets
import string
from typing import Any

MIN_LENGTH = 6
MAX_LENGTH = 128
MAX_COUNT = 10

UPPER = string.ascii_uppercase
LOWER = string.ascii_lowercase
DIGITS = string.digits
DEFAULT_SYMBOLS = "!@#$%^&*()-_=+[]{};:,.?"
AMBIGUOUS = "O0oIl1|`'\"~;:,."

COMPLEXITY_PRESETS: dict[str, dict[str, Any]] = {
    "low": {"length": 10, "upper": 1, "lower": 1, "digit": 1, "symbol": 0},
    "medium": {"length": 14, "upper": 1, "lower": 1, "digit": 2, "symbol": 1},
    "high": {"length": 18, "upper": 2, "lower": 2, "digit": 3, "symbol": 2},
    "paranoid": {"length": 24, "upper": 3, "lower": 3, "digit": 3, "symbol": 3},
}

# Template placeholders (kept as internal class names): A = upper, a = lower, 9 = digit, ! = symbol.
TEMPLATE_TOKENS = {"A", "a", "9", "!"}
TEMPLATE_CLASSES = {"A": "upper", "a": "lower", "9": "digit", "!": "symbol"}


class PasswordGenerationError(ValueError):
    """Raised when the requested constraints cannot be satisfied."""


def _pool_for(flags: dict[str, bool], symbols: str) -> str:
    pool = ""
    if flags["lower"]:
        pool += LOWER
    if flags["upper"]:
        pool += UPPER
    if flags["digit"]:
        pool += DIGITS
    if flags["symbol"]:
        pool += symbols
    return pool


def _parse_template(template: str) -> list[str | None]:
    """Return positional character classes; None marks an unrestricted slot."""
    return [ch if ch in TEMPLATE_TOKENS else None for ch in template]


def _dedupe_adjacent(value: str, max_repeat: int) -> bool:
    if max_repeat <= 0:
        return True
    run = 1
    for prev, cur in zip(value, value[1:]):
        run = run + 1 if cur == prev else 1
        if run > max_repeat:
            return False
    return True


def _normalize_flags(args: dict[str, Any], preset: dict[str, Any]) -> dict[str, bool]:
    def _flag(name: str, preset_key: str) -> bool:
        value = args.get(name)
        return preset[preset_key] > 0 if value is None else bool(value)

    flags = {
        "lower": _flag("require_lower", "lower"),
        "upper": _flag("require_upper", "upper"),
        "digit": _flag("require_digit", "digit"),
        "symbol": _flag("require_symbol", "symbol"),
    }
    if not any(flags.values()):
        raise PasswordGenerationError("至少需要启用一种字符类别（大小写/数字/符号）")
    if flags["symbol"] and not str(args.get("symbols") or "").strip():
        raise PasswordGenerationError("已启用符号但 symbols 为空")
    return flags


def generate_password(
    *,
    complexity: str = "medium",
    length: int | None = None,
    count: int = 1,
    template: str = "",
    require_upper: bool | None = None,
    require_lower: bool | None = None,
    require_digit: bool | None = None,
    require_symbol: bool | None = None,
    symbols: str = DEFAULT_SYMBOLS,
    exclude_ambiguous: bool = False,
    exclude_chars: str = "",
    must_start_with_letter: bool = False,
    max_repeat: int = 0,
) -> dict[str, Any]:
    """Generate one or more passwords satisfying the given constraints."""
    key = str(complexity or "medium").strip().lower()
    if key == "custom":
        preset = {"length": 16, "upper": 1, "lower": 1, "digit": 1, "symbol": 1}
    elif key in COMPLEXITY_PRESETS:
        preset = COMPLEXITY_PRESETS[key]
    else:
        raise PasswordGenerationError(
            f"未知复杂度 {complexity!r}，可选 {', '.join(list(COMPLEXITY_PRESETS) + ['custom'])}"
        )

    total = int(length if length is not None else preset["length"])
    if total < MIN_LENGTH or total > MAX_LENGTH:
        raise PasswordGenerationError(f"长度需在 {MIN_LENGTH}–{MAX_LENGTH} 之间")
    amount = int(count or 1)
    if amount < 1 or amount > MAX_COUNT:
        raise PasswordGenerationError(f"count 需在 1–{MAX_COUNT} 之间")
    repeat_limit = max(0, int(max_repeat or 0))

    flags = _normalize_flags(
        {
            "require_upper": require_upper,
            "require_lower": require_lower,
            "require_digit": require_digit,
            "require_symbol": require_symbol,
            "symbols": symbols,
        },
        preset,
    )
    symbol_pool = "".join(dict.fromkeys(symbols))
    pool = _pool_for(flags, symbol_pool)

    banned = set(exclude_chars or "")
    if exclude_ambiguous:
        banned |= set(AMBIGUOUS)
    if banned:
        pool = "".join(ch for ch in pool if ch not in banned)
        symbol_pool = "".join(ch for ch in symbol_pool if ch not in banned)
        if flags["symbol"] and not symbol_pool:
            raise PasswordGenerationError("排除字符后没有可用的符号")

    fixed: list[str | None] = [None] * total
    if template:
        fixed = _parse_template(template)
        if len(fixed) != total:
            raise PasswordGenerationError(
                f"格式模板长度为 {len(fixed)}，与 length={total} 不一致（A=大写 a=小写 9=数字 !=符号）"
            )

    minimums = {
        "lower": max(preset["lower"], 1 if require_lower else 0) if flags["lower"] else 0,
        "upper": max(preset["upper"], 1 if require_upper else 0) if flags["upper"] else 0,
        "digit": max(preset["digit"], 1 if require_digit else 0) if flags["digit"] else 0,
        "symbol": max(preset["symbol"], 1 if require_symbol else 0) if flags["symbol"] else 0,
    }
    # Template slots already satisfy part of every minimum.
    templates_used = {"lower": 0, "upper": 0, "digit": 0, "symbol": 0}
    for slot in fixed:
        if slot == "a":
            templates_used["lower"] += 1
        elif slot == "A":
            templates_used["upper"] += 1
        elif slot == "9":
            templates_used["digit"] += 1
        elif slot == "!":
            templates_used["symbol"] += 1
    for cls in minimums:
        minimums[cls] = max(0, minimums[cls] - templates_used[cls])
    if sum(minimums.values()) > total:
        raise PasswordGenerationError("各字符类别的最低数量之和超过总长度")

    classes = {
        "lower": "".join(ch for ch in LOWER if ch not in banned),
        "upper": "".join(ch for ch in UPPER if ch not in banned),
        "digit": "".join(ch for ch in DIGITS if ch not in banned),
        "symbol": symbol_pool,
    }
    for cls, chars in classes.items():
        if minimums[cls] and not chars:
            raise PasswordGenerationError(f"需要 {cls} 类字符，但排除后没有可用字符")

    generated: list[str] = []
    seen: set[str] = set()
    attempts = 0
    while len(generated) < amount:
        attempts += 1
        if attempts > 2000:
            raise PasswordGenerationError("约束过紧，无法在合理次数内生成唯一密码，请放宽条件")
        value = _assemble(total, fixed, minimums, classes, pool)
        if value is None:
            continue
        if must_start_with_letter and not value[0].isalpha():
            continue
        if not _dedupe_adjacent(value, repeat_limit):
            continue
        if value in seen:
            continue
        seen.add(value)
        generated.append(value)

    return {
        "passwords": generated,
        "password": generated[0],
        "length": total,
        "complexity": key,
        "classes": [c for c, on in flags.items() if on],
    }


def _assemble(
    total: int,
    fixed: list[str | None],
    minimums: dict[str, int],
    classes: dict[str, str],
    pool: str,
) -> str | None:
    """Keep template slots in place; shuffle the required/minimum tokens across free slots."""
    if not pool:
        return None
    if len(fixed) != total:
        return None
    free_slots = [i for i, slot in enumerate(fixed) if slot is None]
    required: list[str] = []
    for cls, need in minimums.items():
        required.extend([cls] * need)
    if len(required) > len(free_slots):
        # Template slots already cover part of the minimum; clamp instead of failing.
        required = required[: len(free_slots)]
    _shuffle(required)

    out: list[str] = [""] * total
    for pos, slot in zip(free_slots, required):
        out[pos] = secrets.choice(classes[slot])
    remaining = free_slots[len(required) :]
    for pos in remaining:
        out[pos] = secrets.choice(pool)
    for pos, slot in enumerate(fixed):
        if slot is None:
            continue
        alphabet = classes[TEMPLATE_CLASSES.get(slot, slot)]
        if not alphabet:
            return None
        out[pos] = secrets.choice(alphabet)
    return "".join(out)


def _shuffle(items: list[str]) -> None:
    for i in range(len(items) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        items[i], items[j] = items[j], items[i]


def tool_schema() -> dict[str, Any]:
    return {
        "name": "password_generate",
        "description": (
            "Generate a strong password for any sign-up, credential-reset, or account-creation case. "
            "Use this tool instead of inventing passwords. Supports complexity presets "
            "(low/medium/high/paranoid/custom), explicit length, and optional format templates "
            "(A=upper, a=lower, 9=digit, !=symbol; e.g. 'Aa99!!!!'), ambiguity filtering, and "
            "uniqueness via count."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "complexity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "paranoid", "custom"],
                    "description": "Preset strength: low 10 / medium 14 / high 18 / paranoid 24 chars; custom uses the flag defaults.",
                },
                "length": {"type": "integer", "description": f"Total length {MIN_LENGTH}-{MAX_LENGTH}. Overrides the preset length."},
                "count": {"type": "integer", "description": f"How many unique passwords to return (1-{MAX_COUNT}, default 1)."},
                "template": {
                    "type": "string",
                    "description": "Optional positional format: A=uppercase, a=lowercase, 9=digit, !=symbol, any literal char stays fixed. Must match length.",
                },
                "require_upper": {"type": "boolean"},
                "require_lower": {"type": "boolean"},
                "require_digit": {"type": "boolean"},
                "require_symbol": {"type": "boolean"},
                "symbols": {"type": "string", "description": "Allowed symbol set (default !@#$%^&*()-_=+[]{};:,.?)."},
                "exclude_ambiguous": {"type": "boolean", "description": "Drop look-alike chars such as O/0, l/1/I, and confusing symbols."},
                "exclude_chars": {"type": "string", "description": "Extra characters to exclude, e.g. quotes or backslashes."},
                "must_start_with_letter": {"type": "boolean"},
                "max_repeat": {"type": "integer", "description": "Maximum identical adjacent characters (0 = unlimited)."},
            },
        },
    }


def check_password_policy(
    password: str,
    *,
    min_length: int = 0,
    require_upper: bool = False,
    require_lower: bool = False,
    require_digit: bool = False,
    require_symbol: bool = False,
    allowed_symbols: str | None = None,
) -> list[str]:
    """Validate a generated (or site-imposed) password against a target site's format rules."""
    problems: list[str] = []
    if len(password) < int(min_length or 0):
        problems.append(f"长度不足（{len(password)} < {min_length}）")
    if require_upper and not re.search(r"[A-Z]", password):
        problems.append("缺大写字母")
    if require_lower and not re.search(r"[a-z]", password):
        problems.append("缺小写字母")
    if require_digit and not re.search(r"\d", password):
        problems.append("缺数字")
    if require_symbol and not re.search(r"[^A-Za-z0-9]", password):
        problems.append("缺符号")
    if allowed_symbols is not None:
        allowed = set(allowed_symbols)
        bad = sorted({ch for ch in password if not ch.isalnum() and ch not in allowed})
        if bad:
            problems.append("含站方不允许的符号: " + " ".join(bad))
    return problems

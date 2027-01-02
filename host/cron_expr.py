"""Standard 5-field Cron expression parser, validator, and next-run calculator (stdlib-only)."""

from __future__ import annotations

import calendar
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CRON_PRESETS: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@every_15m": "*/15 * * * *",
    "@every_30m": "*/30 * * * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

_DOW_LABELS: tuple[str, ...] = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)

_MAX_SEARCH_YEARS = 4


@dataclass(frozen=True)
class ParsedCron:
    normalized: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    doms: tuple[int, ...]
    months: tuple[int, ...]
    dows: tuple[int, ...]
    dom_restricted: bool
    dow_restricted: bool


def _resolve_timezone(tz_name: str | None) -> ZoneInfo | timezone:
    raw = str(tz_name or "").strip()
    if not raw or raw.upper() in ("UTC", "ETC/UTC", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone.utc


def _parse_atom(token: str, *, lo: int, hi: int, names: dict[str, int] | None, field_name: str) -> int:
    clean = token.strip().lower()
    if not clean:
        raise ValueError(f"Cron {field_name} 字段包含空项")
    if names and clean in names:
        val = names[clean]
    elif clean.isdigit():
        val = int(clean)
    else:
        raise ValueError(f"Cron {field_name} 字段包含非法值：{token!r}")
    if val < lo or val > hi:
        raise ValueError(f"Cron {field_name} 字段数值超出范围（允许 {lo}-{hi}）：{token!r}")
    return val


def _parse_field(
    raw: str,
    *,
    lo: int,
    hi: int,
    field_name: str,
    names: dict[str, int] | None = None,
    map_seven_to_zero: bool = False,
) -> tuple[tuple[int, ...], bool]:
    text = raw.strip()
    if not text:
        raise ValueError(f"Cron {field_name} 字段不能为空")

    values: set[int] = set()
    parts = text.split(",")
    for part in parts:
        seg = part.strip()
        if not seg:
            raise ValueError(f"Cron {field_name} 字段包含空列表项：{raw!r}")

        step = 1
        base = seg
        if "/" in seg:
            pieces = seg.split("/")
            if len(pieces) != 2 or not pieces[0] or not pieces[1]:
                raise ValueError(f"Cron {field_name} 字段步长语法无效：{seg!r}")
            base, step_raw = pieces[0].strip(), pieces[1].strip()
            if not step_raw.isdigit():
                raise ValueError(f"Cron {field_name} 字段步长必须为正整数：{seg!r}")
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Cron {field_name} 字段步长必须大于 0：{seg!r}")

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not bounds[0].strip() or not bounds[1].strip():
                raise ValueError(f"Cron {field_name} 字段范围语法无效：{seg!r}")
            start = _parse_atom(bounds[0], lo=lo, hi=hi, names=names, field_name=field_name)
            end = _parse_atom(bounds[1], lo=lo, hi=hi, names=names, field_name=field_name)
            if start > end:
                raise ValueError(f"Cron {field_name} 字段范围起始值大于结束值：{seg!r}")
        else:
            start = _parse_atom(base, lo=lo, hi=hi, names=names, field_name=field_name)
            if "/" in seg:
                end = hi
            else:
                end = start

        for v in range(start, end + 1, step):
            values.add(0 if (map_seven_to_zero and v == 7) else v)

    if not values:
        raise ValueError(f"Cron {field_name} 字段未匹配任何有效值：{raw!r}")

    restricted = text != "*"
    return tuple(sorted(values)), restricted


def _parse_cron(expr: str) -> ParsedCron:
    if not isinstance(expr, str):
        raise ValueError("Cron 表达式必须为字符串")
    stripped = expr.strip()
    if not stripped:
        raise ValueError("Cron 表达式不能为空")

    low = stripped.lower()
    if low.startswith("@"):
        expanded = CRON_PRESETS.get(low)
        if not expanded:
            allowed = ", ".join(sorted(CRON_PRESETS.keys()))
            raise ValueError(f"不支持的 Cron 预设：{stripped!r}（支持：{allowed}）")
        stripped = expanded

    fields = stripped.split()
    if len(fields) != 5:
        raise ValueError(
            f"Cron 表达式必须包含 5 个字段（分 时 日 月 周），当前收到 {len(fields)} 个字段：{expr!r}"
        )

    f_min, f_hour, f_dom, f_mon, f_dow = fields
    minutes, _ = _parse_field(f_min, lo=0, hi=59, field_name="minute(分)")
    hours, _ = _parse_field(f_hour, lo=0, hi=23, field_name="hour(时)")
    doms, dom_restricted = _parse_field(f_dom, lo=1, hi=31, field_name="dom(日)")
    months, _ = _parse_field(f_mon, lo=1, hi=12, field_name="month(月)", names=_MONTH_NAMES)
    dows, dow_restricted = _parse_field(
        f_dow, lo=0, hi=7, field_name="dow(周)", names=_DOW_NAMES, map_seven_to_zero=True
    )

    normalized = " ".join(fields)
    return ParsedCron(
        normalized=normalized,
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )


def validate_cron_expression(expr: str) -> str:
    """Validate a standard 5-field Cron expression (or preset) and return its normalized form."""
    parsed = _parse_cron(expr)
    return parsed.normalized


def _day_matches(year: int, month: int, day: int, spec: ParsedCron) -> bool:
    dom_ok = day in spec.doms
    # Python weekday(): Monday=0..Sunday=6 -> Cron DOW: Sunday=0, Monday=1..Saturday=6
    cron_dow = (datetime(year, month, day).weekday() + 1) % 7
    dow_ok = cron_dow in spec.dows
    if spec.dom_restricted and spec.dow_restricted:
        return dom_ok or dow_ok
    if spec.dom_restricted:
        return dom_ok
    if spec.dow_restricted:
        return dow_ok
    return True


def _next_ge(sorted_vals: tuple[int, ...], target: int) -> int | None:
    for v in sorted_vals:
        if v >= target:
            return v
    return None


def _advance_minute(y: int, m: int, d: int, H: int, M: int) -> tuple[int, int, int, int, int]:
    M += 1
    if M >= 60:
        M = 0
        H += 1
        if H >= 24:
            H = 0
            d += 1
            if d > calendar.monthrange(y, m)[1]:
                d = 1
                m += 1
                if m > 12:
                    m = 1
                    y += 1
    return y, m, d, H, M


def _advance_day(y: int, m: int, d: int) -> tuple[int, int, int, int, int]:
    d += 1
    if d > calendar.monthrange(y, m)[1]:
        d = 1
        m += 1
        if m > 12:
            m = 1
            y += 1
    return y, m, d, 0, 0


def next_cron_timestamp(expr: str, *, after: float | None = None, tz_name: str = "UTC") -> float:
    """Compute the next UNIX timestamp strictly after `after` matching `expr` in `tz_name`."""
    spec = _parse_cron(expr)
    tz = _resolve_timezone(tz_name)
    after_ts = time.time() if after is None else float(after)
    if not math.isfinite(after_ts):
        raise ValueError("起始时间戳必须为有效数字")

    # Advance to the first whole-minute boundary strictly after `after_ts`.
    first_min_ts = (math.floor(after_ts / 60.0) + 1) * 60.0
    start_dt = datetime.fromtimestamp(first_min_ts, tz=tz).replace(second=0, microsecond=0)
    y, m, d, H, M = start_dt.year, start_dt.month, start_dt.day, start_dt.hour, start_dt.minute

    # Bounded search up to 4 years (+ 1 day cushion for leap-year boundary).
    max_ts = after_ts + (_MAX_SEARCH_YEARS * 366 + 1) * 86400.0
    end_year = start_dt.year + _MAX_SEARCH_YEARS + 1

    min_month = spec.months[0]
    min_hour = spec.hours[0]
    min_minute = spec.minutes[0]

    while y <= end_year:
        if m not in spec.months:
            nm = _next_ge(spec.months, m)
            if nm is not None:
                m, d, H, M = nm, 1, min_hour, min_minute
            else:
                y, m, d, H, M = y + 1, min_month, 1, min_hour, min_minute
            continue

        days_in_month = calendar.monthrange(y, m)[1]
        if d > days_in_month or not _day_matches(y, m, d, spec):
            if d > days_in_month:
                m += 1
                d, H, M = 1, min_hour, min_minute
                if m > 12:
                    y, m = y + 1, min_month
            else:
                y, m, d, H, M = _advance_day(y, m, d)
            continue

        if H not in spec.hours:
            nh = _next_ge(spec.hours, H)
            if nh is not None:
                H, M = nh, min_minute
            else:
                y, m, d, H, M = _advance_day(y, m, d)
            continue

        if M not in spec.minutes:
            nmin = _next_ge(spec.minutes, M)
            if nmin is not None:
                M = nmin
            else:
                H += 1
                M = min_minute
                if H >= 24:
                    y, m, d, H, M = _advance_day(y, m, d)
            continue

        # Candidate wall time matches all 5 fields; verify real instant in `tz` (DST-safe).
        matched_ts: float | None = None
        for fold in (0, 1):
            cand = datetime(y, m, d, H, M, 0, tzinfo=tz, fold=fold)
            rt = cand.astimezone(timezone.utc).astimezone(tz)
            if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (y, m, d, H, M):
                # Non-existent local wall time skipped by DST spring-forward.
                break
            ts = cand.timestamp()
            if ts > after_ts:
                matched_ts = ts
                break

        if matched_ts is not None:
            if matched_ts > max_ts:
                break
            return matched_ts

        y, m, d, H, M = _advance_minute(y, m, d, H, M)

    raise ValueError(f"Cron 表达式 {spec.normalized!r} 在未来 {_MAX_SEARCH_YEARS} 年内无有效触发时间")


def preview_cron_runs(
    expr: str,
    *,
    count: int = 5,
    after: float | None = None,
    tz_name: str = "UTC",
) -> list[float]:
    """Return the next `count` UNIX timestamps matching `expr` in `tz_name`."""
    normalized = validate_cron_expression(expr)
    capped = max(1, min(int(count or 5), 50))
    cursor = time.time() if after is None else float(after)
    runs: list[float] = []
    for _ in range(capped):
        ts = next_cron_timestamp(normalized, after=cursor, tz_name=tz_name)
        runs.append(ts)
        cursor = ts
    return runs


def describe_cron(expr: str) -> str:
    """Return a concise human-friendly summary for a validated 5-field Cron expression."""
    spec = _parse_cron(expr)
    f_min, f_hour, f_dom, f_mon, f_dow = spec.normalized.split()

    if spec.normalized == "* * * * *":
        return "Every minute"
    if f_min.startswith("*/") and f_hour == "*" and f_dom == "*" and f_mon == "*" and f_dow == "*":
        step = f_min.split("/", 1)[1]
        return f"Every {step} minutes"
    if f_hour == "*" and f_dom == "*" and f_mon == "*" and f_dow == "*" and len(spec.minutes) == 1:
        return f"Hourly at :{spec.minutes[0]:02d}"
    if (
        f_dom == "*"
        and f_mon == "*"
        and f_dow == "*"
        and len(spec.hours) == 1
        and len(spec.minutes) == 1
    ):
        return f"Daily at {spec.hours[0]:02d}:{spec.minutes[0]:02d}"
    if (
        f_dom == "*"
        and f_mon == "*"
        and spec.dow_restricted
        and len(spec.hours) == 1
        and len(spec.minutes) == 1
    ):
        days = ", ".join(_DOW_LABELS[d] for d in spec.dows)
        return f"Weekly on {days} at {spec.hours[0]:02d}:{spec.minutes[0]:02d}"
    if (
        spec.dom_restricted
        and f_mon == "*"
        and not spec.dow_restricted
        and len(spec.hours) == 1
        and len(spec.minutes) == 1
    ):
        doms = ", ".join(str(d) for d in spec.doms)
        return f"Monthly on day {doms} at {spec.hours[0]:02d}:{spec.minutes[0]:02d}"

    parts: list[str] = []
    if len(spec.hours) == 1 and len(spec.minutes) == 1:
        parts.append(f"At {spec.hours[0]:02d}:{spec.minutes[0]:02d}")
    else:
        parts.append(f"Minute {f_min}, Hour {f_hour}")
    if spec.dom_restricted:
        parts.append(f"DOM {f_dom}")
    if f_mon != "*":
        parts.append(f"Month {f_mon}")
    if spec.dow_restricted:
        parts.append(f"DOW {', '.join(_DOW_LABELS[d] for d in spec.dows)}")
    return " · ".join(parts)

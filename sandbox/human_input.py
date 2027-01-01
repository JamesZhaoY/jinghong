"""Human-like input primitives shared by every browser engine.

Everything here is dependency-free (no Playwright import) so the trajectory and
timing generators can be unit-tested on the host without a browser. The async
executors take a Playwright ``Page`` / ``Locator`` but only use duck-typed methods
(``mouse.move/down/up/wheel``, ``keyboard.press``).

Humanization levels:
    0 = off      -- original behaviour, no extra latency
    1 = balanced -- default; randomised timing + curved pointer paths
    2 = strict   -- slower, more jitter, dwell before click; for risk-controlled sites
"""

from __future__ import annotations

import asyncio
import math
import random
from typing import Any

HUMANIZE_LEVELS = (0, 1, 2)


def normalize_humanize_level(value: Any, default: int = 1) -> int:
    """Coerce ``off/balanced/strict`` strings or ints into 0/1/2."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, str):
        key = value.strip().lower()
        return {"off": 0, "none": 0, "balanced": 1, "default": 1, "strict": 2, "high": 2}.get(key, default)
    if isinstance(value, (int, float)):
        lvl = int(value)
        return lvl if lvl in HUMANIZE_LEVELS else default
    return default


class HumanizeProfile:
    """Timing ranges (ms) and shape parameters for one humanization level."""

    __slots__ = (
        "level",
        "move_steps_min",
        "move_steps_max",
        "fitts_a_ms",
        "fitts_b_ms",
        "dwell_min_ms",
        "dwell_max_ms",
        "press_min_ms",
        "press_max_ms",
        "after_click_min_ms",
        "after_click_max_ms",
        "key_gap_min_ms",
        "key_gap_max_ms",
        "key_hold_min_ms",
        "key_hold_max_ms",
        "scroll_chunks_min",
        "scroll_chunks_max",
        "scroll_gap_min_ms",
        "scroll_gap_max_ms",
        "curvature",
        "jitter_px",
        "aim_sigma",
    )

    def __init__(self, *, level: int, **ranges: float) -> None:
        self.level = level
        for name in self.__slots__[1:]:
            setattr(self, name, ranges[name])


_PROFILES = {
    1: HumanizeProfile(
        level=1,
        move_steps_min=14,
        move_steps_max=30,
        fitts_a_ms=120.0,
        fitts_b_ms=90.0,
        dwell_min_ms=60,
        dwell_max_ms=160,
        press_min_ms=55,
        press_max_ms=120,
        after_click_min_ms=180,
        after_click_max_ms=380,
        key_gap_min_ms=60,
        key_gap_max_ms=160,
        key_hold_min_ms=40,
        key_hold_max_ms=90,
        scroll_chunks_min=2,
        scroll_chunks_max=5,
        scroll_gap_min_ms=40,
        scroll_gap_max_ms=120,
        curvature=0.18,
        jitter_px=1.2,
        aim_sigma=0.22,
    ),
    2: HumanizeProfile(
        level=2,
        move_steps_min=22,
        move_steps_max=44,
        fitts_a_ms=200.0,
        fitts_b_ms=140.0,
        dwell_min_ms=120,
        dwell_max_ms=320,
        press_min_ms=80,
        press_max_ms=160,
        after_click_min_ms=350,
        after_click_max_ms=700,
        key_gap_min_ms=90,
        key_gap_max_ms=240,
        key_hold_min_ms=60,
        key_hold_max_ms=130,
        scroll_chunks_min=3,
        scroll_chunks_max=7,
        scroll_gap_min_ms=70,
        scroll_gap_max_ms=180,
        curvature=0.24,
        jitter_px=2.0,
        aim_sigma=0.18,
    ),
}


def humanize_profile(level: Any) -> HumanizeProfile | None:
    """Return the profile for ``level`` or ``None`` when humanization is off."""
    return _PROFILES.get(normalize_humanize_level(level, default=1))


# ---------------------------------------------------------------------------
# Pointer trajectory
# ---------------------------------------------------------------------------


def fitts_duration_ms(distance_px: float, target_w_px: float, profile: HumanizeProfile) -> float:
    """Fitts's law: movement time grows with distance and shrinks with target width."""
    dist = max(1.0, float(distance_px))
    width = max(4.0, float(target_w_px))
    return profile.fitts_a_ms + profile.fitts_b_ms * math.log2(dist / width + 1.0)


def bezier_path(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int,
    curvature: float,
    jitter_px: float,
    rng: random.Random,
) -> list[tuple[float, float]]:
    """Cubic Bezier path from ``start`` to ``end`` with randomised control points.

    Control points sit off the straight line by ``curvature * distance``, giving a
    gentle arc. Small lateral jitter is added to interior points and tapered to zero
    at both ends so the path still lands exactly on target.
    """
    sx, sy = start
    ex, ey = end
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if steps <= 0 or dist < 1.0:
        return [(ex, ey)]
    ux, uy = dx / dist, dy / dist
    px, py = -uy, ux
    bend1 = rng.uniform(-curvature, curvature) * dist
    bend2 = rng.uniform(-curvature, curvature) * dist
    c1 = (sx + dx * 0.3 + px * bend1, sy + dy * 0.3 + py * bend1)
    c2 = (sx + dx * 0.7 + px * bend2, sy + dy * 0.7 + py * bend2)
    phase = rng.uniform(0, math.tau)
    freq = rng.uniform(1.5, 3.5)
    points: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = i / steps
        eased = 1 - (1 - t) ** 3  # ease-out: humans decelerate into the target
        mt = 1 - eased
        x = mt**3 * sx + 3 * mt**2 * eased * c1[0] + 3 * mt * eased**2 * c2[0] + eased**3 * ex
        y = mt**3 * sy + 3 * mt**2 * eased * c1[1] + 3 * mt * eased**2 * c2[1] + eased**3 * ey
        taper = math.sin(math.pi * t)
        j = taper * jitter_px * math.sin(math.tau * freq * t + phase)
        points.append((x + px * j, y + py * j))
    points[-1] = (ex, ey)
    return points


def click_offset_in_box(box: dict[str, Any] | None, *, aim_sigma: float, rng: random.Random) -> tuple[float, float]:
    """Pick a click point inside ``box``; gaussian-biased to the centre, clamped to a safe inset."""
    width = max(1.0, float((box or {}).get("width") or 1.0))
    height = max(1.0, float((box or {}).get("height") or 1.0))
    ox = float((box or {}).get("x") or 0.0)
    oy = float((box or {}).get("y") or 0.0)
    if width <= 6 or height <= 6:
        return ox + width / 2, oy + height / 2
    fx = fy = 0.5
    for _ in range(6):
        cx = 0.5 + rng.gauss(0.0, aim_sigma)
        cy = 0.5 + rng.gauss(0.0, aim_sigma)
        if 0.12 <= cx <= 0.88 and 0.12 <= cy <= 0.88:
            fx, fy = cx, cy
            break
    return ox + width * fx, oy + height * fy


# ---------------------------------------------------------------------------
# Keyboard timing
# ---------------------------------------------------------------------------

_FAST_DIGRAPHS = {
    "th", "he", "in", "er", "an", "re", "on", "at", "en", "nd", "ti", "es", "or", "te", "of", "ed", "is", "it",
    "al", "ar", "st", "to", "nt", "ng", "se", "ha", "as", "ou", "io", "le", "ve", "co", "me", "de", "hi", "ri",
    "ro", "ic", "ne", "ea", "ra", "ce", "li", "ch", "ll", "be", "ma", "si", "om", "ur",
}


def keystroke_delays(text: str, *, gap_min_ms: int, gap_max_ms: int, rng: random.Random) -> list[int]:
    """Per-character delays (ms) with gaussian spacing and word/punctuation pauses."""
    if not text:
        return []
    lo, hi = float(gap_min_ms), float(gap_max_ms)
    mid = (lo + hi) / 2.0
    spread = max(1.0, (hi - lo) / 2.0)
    delays: list[int] = []
    for idx, ch in enumerate(text):
        base = mid + rng.gauss(0.0, spread * 0.6)
        if idx > 0 and (text[idx - 1] + ch).lower() in _FAST_DIGRAPHS:
            base *= 0.72
        base = max(lo, min(hi, base))
        # the pause happens *after* the space/punctuation, i.e. before the next char
        if idx > 0 and text[idx - 1] in " ,.!?;:\n":
            base += rng.uniform(60.0, 220.0)
        if ch.isupper():
            base += rng.uniform(15.0, 45.0)
        delays.append(int(round(base)))
    return delays


def scroll_bursts(
    delta_y: int,
    *,
    chunks_min: int,
    chunks_max: int,
    gap_min_ms: int,
    gap_max_ms: int,
    rng: random.Random,
) -> list[tuple[int, int]]:
    """Split a scroll into uneven wheel events with decaying amplitude (inertia).

    Returns ``[(wheel_delta, gap_ms_before_this_event), ...]``. Wheel deltas sum
    exactly to ``delta_y`` so the final scroll position is preserved.
    """
    total = int(delta_y)
    if total == 0:
        return []
    sign = 1 if total > 0 else -1
    mag = abs(total)
    chunks = 1 if mag < 60 else max(1, rng.randint(chunks_min, chunks_max))
    weights = [rng.uniform(0.6, 1.4) * (1.0 + 0.9 / (i + 1)) for i in range(chunks)]
    weight_sum = sum(weights)
    parts = [int(round(mag * w / weight_sum)) for w in weights]
    parts[-1] += mag - sum(parts)
    parts = [p for p in parts if p > 0]
    return [(sign * part, 0 if i == 0 else rng.randint(gap_min_ms, gap_max_ms)) for i, part in enumerate(parts)]


# ---------------------------------------------------------------------------
# Async executors (duck-typed Playwright objects)
# ---------------------------------------------------------------------------


async def current_pointer(page: Any, default: tuple[float, float]) -> tuple[float, float]:
    """Best-effort read of the last pointer position recorded by the page (returns ``default`` on failure)."""
    try:
        pos = await asyncio.wait_for(
            page.evaluate("() => { const s = window.__jhLastPointer || null; return s ? [s.x, s.y] : null; }"),
            timeout=0.3,
        )
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            x, y = float(pos[0]), float(pos[1])
            if math.isfinite(x) and math.isfinite(y):
                return x, y
    except Exception:
        pass
    return default


def _clamp(point: tuple[float, float], viewport: tuple[float, float] | None) -> tuple[float, float]:
    if viewport is None:
        return point
    return max(0.0, min(viewport[0] - 1.0, point[0])), max(0.0, min(viewport[1] - 1.0, point[1]))


async def human_move(
    page: Any,
    start: tuple[float, float] | None,
    end: tuple[float, float],
    *,
    profile: HumanizeProfile,
    rng: random.Random,
    viewport: tuple[float, float] | None = None,
) -> None:
    """Move the pointer along a curved path. ``start=None`` tracks from the last known position."""
    mouse = getattr(page, "mouse", None)
    if mouse is None or not hasattr(mouse, "move"):
        return
    ex, ey = _clamp(end, viewport)
    if start is None:
        sx, sy = await current_pointer(page, default=_clamp((ex - 60.0, ey + 40.0), viewport))
    else:
        sx, sy = start
    dist = math.hypot(ex - sx, ey - sy)
    steps = rng.randint(profile.move_steps_min, profile.move_steps_max)
    if dist < 12.0:
        steps = max(3, steps // 3)
    duration_ms = fitts_duration_ms(dist, 24.0, profile)
    path = bezier_path(
        (sx, sy), (ex, ey), steps=steps, curvature=profile.curvature, jitter_px=profile.jitter_px, rng=rng
    )
    per_step_ms = max(6.0, duration_ms / max(1, len(path)))
    for i, (x, y) in enumerate(path):
        await mouse.move(round(x, 1), round(y, 1))
        if i < len(path) - 1:
            await asyncio.sleep(per_step_ms / 1000.0)
    await mouse.move(round(ex, 1), round(ey, 1))


async def human_click(
    page: Any,
    box: dict[str, Any],
    *,
    profile: HumanizeProfile,
    rng: random.Random,
    viewport: tuple[float, float] | None = None,
) -> tuple[float, float]:
    """Move to a jittered point inside ``box``, dwell, then press/release with human timing."""
    target = _clamp(click_offset_in_box(box, aim_sigma=profile.aim_sigma, rng=rng), viewport)
    await human_move(page, None, target, profile=profile, rng=rng, viewport=viewport)
    await asyncio.sleep(rng.uniform(profile.dwell_min_ms, profile.dwell_max_ms) / 1000.0)
    await page.mouse.down()
    await asyncio.sleep(rng.uniform(profile.press_min_ms, profile.press_max_ms) / 1000.0)
    await page.mouse.up()
    await asyncio.sleep(rng.uniform(profile.after_click_min_ms, profile.after_click_max_ms) / 1000.0)
    return target


async def human_scroll(page: Any, delta_y: int, *, profile: HumanizeProfile, rng: random.Random) -> bool:
    """Scroll in uneven bursts that sum exactly to ``delta_y``. Returns False if the page has no wheel."""
    mouse = getattr(page, "mouse", None)
    if mouse is None or not hasattr(mouse, "wheel"):
        return False
    bursts = scroll_bursts(
        delta_y,
        chunks_min=profile.scroll_chunks_min,
        chunks_max=profile.scroll_chunks_max,
        gap_min_ms=profile.scroll_gap_min_ms,
        gap_max_ms=profile.scroll_gap_max_ms,
        rng=rng,
    )
    if not bursts:
        return
    await mouse.wheel(0, bursts[0][0])
    for delta, gap_ms in bursts[1:]:
        await asyncio.sleep(gap_ms / 1000.0)
        await mouse.wheel(0, delta)
    await asyncio.sleep(rng.uniform(40, 110) / 1000.0)
    return True


async def human_type(locator: Any, text: str, *, profile: HumanizeProfile, rng: random.Random) -> None:
    """Type char-by-char with variable inter-key gaps (React/Vue controlled-input safe).

    Uses ``press_sequentially`` per character (the same primitive the non-humanized
    path uses) so controlled-input semantics and page hooks stay identical; only the
    inter-key timing differs. Falls back to ``press`` when ``press_sequentially`` is
    unavailable.
    """
    delays = keystroke_delays(text, gap_min_ms=profile.key_gap_min_ms, gap_max_ms=profile.key_gap_max_ms, rng=rng)
    has_seq = hasattr(locator, "press_sequentially")
    for ch, delay in zip(text, delays, strict=True):
        if has_seq:
            await locator.press_sequentially(ch, delay=0)
        else:
            await locator.press(ch)
        await asyncio.sleep(delay / 1000.0)


async def human_press_key(page: Any, key: str, *, profile: HumanizeProfile, rng: random.Random) -> None:
    """Press and release a key with a human hold duration.

    Combo keys (``Shift+A``, ``Control+c``) are split into modifiers + base key so each
    modifier gets its own hold/release; plain keys use a single down/up pair.
    """
    keyboard = getattr(page, "keyboard", None)
    if keyboard is None or not all(hasattr(keyboard, m) for m in ("down", "up")):
        # No low-level key API: fall back to a plain press, still with a human hold gap.
        if keyboard is not None and hasattr(keyboard, "press"):
            await keyboard.press(key)
            await asyncio.sleep(rng.uniform(profile.key_hold_min_ms, profile.key_hold_max_ms) / 1000.0)
        return
    parts = [p.strip() for p in str(key).split("+") if p.strip()]
    modifiers = [p for p in parts[:-1]] if len(parts) > 1 else []
    base = parts[-1] if parts else str(key)
    for mod in modifiers:
        await keyboard.down(mod)
        await asyncio.sleep(rng.uniform(30, 80) / 1000.0)
    await keyboard.down(base)
    await asyncio.sleep(rng.uniform(profile.key_hold_min_ms, profile.key_hold_max_ms) / 1000.0)
    await keyboard.up(base)
    for mod in reversed(modifiers):
        await asyncio.sleep(rng.uniform(20, 60) / 1000.0)
        await keyboard.up(mod)

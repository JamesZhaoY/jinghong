"""Site-scoped CAPTCHA routing policy.

Every verification challenge is not worth the same amount of effort. A site that always
shows the same Turnstile widget does not need the full probe → vision-pick → apply loop
on every visit: remembering what a site tends to serve lets the orchestrator pick the
cheapest viable path first and only escalate when that path actually fails.

This module is deliberately dependency-free and side-effect free except for the optional
JSON persistence. It answers one question — "given this site and its recent history, which
path should I try first?" — and records the outcome so the answer gets better over time.

Paths, cheapest first:
    direct     - a bare checkbox / non-interactive widget; one click is enough
    grid       - interactive tile grid; needs the vision-assisted driver loop
    text       - image/arithmetic/text captcha; needs a vision read, no grid
    challenge  - interstitial challenge page; needs a page reload / clearance flow
    unknown    - no reliable history; probe the DOM first
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Ordered cheapest → most expensive. Used to break ties when two paths look equally good.
PATH_ORDER: tuple[str, ...] = ("direct", "grid", "text", "challenge", "unknown")

# A site's remembered path is only trusted for this long. Challenge kinds do change
# (a site rolls out Turnstile, retires reCAPTCHA), so history must expire.
DEFAULT_TTL_SECONDS = 7 * 24 * 3600

# After this many consecutive failures on a remembered path, stop trusting it and fall back
# to a fresh probe. This is what stops a stale memory from pinning a site to a dead path.
MAX_CONSECUTIVE_FAILURES = 3

# History is a bounded LRU-ish map; hosts beyond this are evicted oldest-first.
MAX_TRACKED_SITES = 2000

_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")


def normalize_site(url_or_host: str) -> str:
    """Reduce a URL or host string to a bare, comparable host (no scheme, port, or www.)."""
    raw = (url_or_host or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        try:
            host = (urlsplit(raw).hostname or "").strip().lower()
        except ValueError:
            host = ""
    else:
        host = raw.split("/", 1)[0]
        if ":" in host and not host.startswith("["):
            host = host.split(":", 1)[0]
    host = host.strip(".")
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    return host if host and _HOST_RE.match(host) else ""


def site_key(url_or_host: str, sitekey: str = "") -> str:
    """Build the memory key for a site. Include the sitekey when known so two widgets on
    the same host (login vs. register) do not share a remembered path."""
    host = normalize_site(url_or_host)
    sk = re.sub(r"[^A-Za-z0-9_-]", "", (sitekey or "").strip())[:80]
    return f"{host}|{sk}" if sk else host


def classify_kind(raw_kind: str) -> str:
    """Map a driver's reported challenge kind onto a routing path.

    The driver speaks in concrete widget names (recaptcha_anchor, hcaptcha, turnstile,
    ...); the policy speaks in cost tiers. Unknown values stay `unknown` rather than
    guessing — a wrong guess costs a full round trip.
    """
    kind = (raw_kind or "").strip().lower()
    if kind in ("none", ""):
        return "none"
    if kind in ("recaptcha_anchor", "hcaptcha", "turnstile", "checkbox"):
        return "direct"
    # The frame driver reports `recaptcha_grid` / `recaptcha_challenge`; older callers and
    # tests use `recaptcha_bframe`. Both mean "interactive tiles".
    if kind in ("recaptcha_bframe", "recaptcha_grid", "grid", "image_grid"):
        return "grid"
    if kind in ("text", "arithmetic", "slider", "audio"):
        return "text"
    if kind in ("challenge", "interstitial", "challenge_page", "cloudflare_challenge"):
        return "challenge"
    return "unknown"


@dataclass
class SiteRecord:
    """What we remember about one site's challenges."""

    site: str
    path_hint: str = "unknown"
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    last_kind: str = ""
    last_seen_at: float = 0.0
    last_success_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "path_hint": self.path_hint,
            "successes": self.successes,
            "failures": self.failures,
            "consecutive_failures": self.consecutive_failures,
            "last_kind": self.last_kind,
            "last_seen_at": self.last_seen_at,
            "last_success_at": self.last_success_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SiteRecord":
        return cls(
            site=str(data.get("site") or ""),
            path_hint=str(data.get("path_hint") or "unknown"),
            successes=int(data.get("successes") or 0),
            failures=int(data.get("failures") or 0),
            consecutive_failures=int(data.get("consecutive_failures") or 0),
            last_kind=str(data.get("last_kind") or ""),
            last_seen_at=float(data.get("last_seen_at") or 0.0),
            last_success_at=float(data.get("last_success_at") or 0.0),
        )


@dataclass
class RoutingDecision:
    """The answer to 'which path first?', with enough provenance for the model to trust it."""

    site: str
    path: str
    source: str  # "history" | "probe" | "default"
    confidence: float  # 0..1
    note: str = ""
    record: SiteRecord | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "path": self.path,
            "source": self.source,
            "confidence": round(self.confidence, 2),
            "note": self.note,
        }


def _confidence(record: SiteRecord, now: float, ttl: int) -> float:
    """Confidence in a remembered path: more successes and a fresher sighting mean more,
    failures on the current streak mean less."""
    if record.successes + record.failures <= 0:
        return 0.0
    age = max(0.0, now - (record.last_success_at or record.last_seen_at))
    freshness = max(0.0, 1.0 - age / max(1, ttl))
    success_ratio = record.successes / max(1, record.successes + record.failures)
    penalty = 1.0 / (1.0 + record.consecutive_failures)
    return max(0.0, min(1.0, success_ratio * freshness * penalty))


class CaptchaPolicy:
    """Site-scoped, persisted routing memory for verification challenges.

    The orchestrator asks `decide()` before spending a vision call, and calls
    `record_success()` / `record_failure()` afterwards. Everything is best-effort: a
    missing or corrupt store degrades to `unknown`, never raises.
    """

    def __init__(
        self,
        store_path: Path | str | None = None,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        now: Any = None,
    ) -> None:
        self._path = Path(store_path) if store_path else None
        self._ttl = max(60, int(ttl_seconds))
        self._now = now or time.time
        self._lock = threading.RLock()
        self._records: dict[str, SiteRecord] = {}
        self._loaded = False

    # ----- persistence -------------------------------------------------------------

    def _load(self) -> None:
        if self._loaded or self._path is None:
            self._loaded = True
            return
        self._loaded = True
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError:
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        sites = data.get("sites") if isinstance(data, dict) else None
        if not isinstance(sites, dict):
            return
        for key, item in sites.items():
            if not isinstance(item, dict):
                continue
            rec = SiteRecord.from_dict({**item, "site": str(item.get("site") or key)})
            if rec.site:
                self._records[rec.site] = rec

    def _save_locked(self) -> None:
        if self._path is None:
            return
        payload = {
            "version": 1,
            "updated_at": self._now(),
            "sites": {k: v.to_dict() for k, v in self._records.items()},
        }
        tmp = self._path.with_name(self._path.name + f".{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # ----- core --------------------------------------------------------------------

    def _evict_locked(self) -> None:
        if len(self._records) <= MAX_TRACKED_SITES:
            return
        overflow = len(self._records) - MAX_TRACKED_SITES
        oldest = sorted(self._records.values(), key=lambda r: r.last_seen_at)[:overflow]
        for rec in oldest:
            self._records.pop(rec.site, None)

    def decide(self, url_or_host: str, *, sitekey: str = "", probe_kind: str = "") -> RoutingDecision:
        """Choose the cheapest path to try first.

        A live `probe_kind` (the driver already looked at the DOM) always wins — there is
        nothing to predict. Otherwise, a fresh, reliable history wins; with no usable
        history the answer is `unknown`, which tells the caller to probe.
        """
        site = site_key(url_or_host, sitekey)
        with self._lock:
            self._load()
            if probe_kind:
                path = classify_kind(probe_kind)
                if path and path != "none":
                    return RoutingDecision(
                        site=site,
                        path=path,
                        source="probe",
                        confidence=1.0,
                        note=f"driver reported '{probe_kind}'",
                    )
            rec = self._records.get(site)
            if rec is None:
                return RoutingDecision(
                    site=site,
                    path="unknown",
                    source="default",
                    confidence=0.0,
                    note="no history for this site; probe the DOM first",
                )
            now = self._now()
            stale = now - (rec.last_seen_at or 0) > self._ttl
            if stale or rec.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                reason = "history expired" if stale else "repeated failures on the remembered path"
                return RoutingDecision(
                    site=site,
                    path="unknown",
                    source="default",
                    confidence=0.0,
                    note=f"{reason}; probe again",
                    record=rec,
                )
            conf = _confidence(rec, now, self._ttl)
            if conf <= 0.05 or rec.path_hint not in PATH_ORDER:
                return RoutingDecision(
                    site=site,
                    path="unknown",
                    source="default",
                    confidence=conf,
                    note="history too weak to act on; probe",
                    record=rec,
                )
            return RoutingDecision(
                site=site,
                path=rec.path_hint,
                source="history",
                confidence=conf,
                note=f"{rec.successes} success(es) / {rec.failures} failure(s), last kind '{rec.last_kind}'",
                record=rec,
            )

    def _get_locked(self, site: str) -> SiteRecord:
        rec = self._records.get(site)
        if rec is None:
            rec = SiteRecord(site=site)
            self._records[site] = rec
        return rec

    def record_success(self, url_or_host: str, *, sitekey: str = "", kind: str = "") -> SiteRecord:
        """Record that a path cleared the challenge; strengthens the remembered hint."""
        site = site_key(url_or_host, sitekey)
        with self._lock:
            self._load()
            rec = self._get_locked(site)
            now = self._now()
            rec.successes += 1
            rec.consecutive_failures = 0
            rec.last_seen_at = now
            rec.last_success_at = now
            if kind:
                rec.last_kind = kind
                path = classify_kind(kind)
                if path not in ("none", "unknown"):
                    rec.path_hint = path
            self._evict_locked()
            self._save_locked()
            return rec

    def record_failure(self, url_or_host: str, *, sitekey: str = "", kind: str = "") -> SiteRecord:
        """Record a failed attempt; enough consecutive failures demote the site to `unknown`."""
        site = site_key(url_or_host, sitekey)
        with self._lock:
            self._load()
            rec = self._get_locked(site)
            now = self._now()
            rec.failures += 1
            rec.consecutive_failures += 1
            rec.last_seen_at = now
            if kind:
                rec.last_kind = kind
            if rec.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                rec.path_hint = "unknown"
            self._evict_locked()
            self._save_locked()
            return rec

    def snapshot(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return the most recently seen sites, for a diagnostics view."""
        with self._lock:
            self._load()
            recs = sorted(self._records.values(), key=lambda r: r.last_seen_at, reverse=True)
            return [r.to_dict() for r in recs[: max(0, int(limit))]]

    def forget(self, url_or_host: str, *, sitekey: str = "") -> bool:
        """Drop a site's memory (e.g. after a site changes its challenge kind)."""
        site = site_key(url_or_host, sitekey)
        with self._lock:
            self._load()
            existed = self._records.pop(site, None) is not None
            if existed:
                self._save_locked()
            return existed

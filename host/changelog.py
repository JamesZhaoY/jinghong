"""Parse CHANGELOG.md into structured release entries for the console's version panel.

The file is the single source of truth: it is written by hand at release time and shipped
inside the image, so the panel needs no network access and works on an air-gapped install.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
# A body that opens with a line that is nothing but bold text is the release headline.
_BOLD_LINE_RE = re.compile(r"^\*\*(.+?)\*\*$")
_MAX_ENTRIES = 12


def _clean_heading(text: str) -> tuple[str, str, str]:
    """Split a `## v1.1.0 — 标题` heading into (version, date, headline)."""
    raw = text.strip()
    date = ""
    m = _DATE_RE.search(raw)
    if m:
        date = m.group(1)
        raw = (raw[: m.start()] + raw[m.end() :]).strip(" -—·()[]")

    # Version and title are commonly separated by an em/en dash or a colon.
    parts = re.split(r"\s+[—–]\s+|\s+-\s+|\s*[:：]\s*", raw, maxsplit=1)
    version = parts[0].strip()
    headline = parts[1].strip() if len(parts) > 1 else ""
    # Keep a bare "1.1.0" recognizable as a version; strip any stray leading v? No —
    # the file uses `v1.1.0`, and matching the tag is more useful than normalizing.
    return version, date, headline


def parse_changelog(raw_text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in raw_text.replace("\r\n", "\n").split("\n"):
        m = _HEADING_RE.match(line)
        if m:
            version, date, headline = _clean_heading(m.group(1))
            if not version:
                continue
            current = {
                "version": version,
                "date": date,
                "headline": headline,
                "body": [],
            }
            entries.append(current)
            continue
        if current is not None:
            current["body"].append(line)

    for entry in entries:
        body_lines = list(entry["body"])
        # If the heading carried no title, the release headline is usually the first
        # bold-only line of the body ("**登录鉴权、移动端适配与可选 HTTPS**").
        if not entry["headline"]:
            for idx, raw in enumerate(body_lines):
                stripped = raw.strip()
                if not stripped:
                    continue
                m = _BOLD_LINE_RE.match(stripped)
                if m:
                    entry["headline"] = m.group(1).strip()
                    body_lines.pop(idx)
                break
        entry["body"] = "\n".join(body_lines).strip()
    return entries[:_MAX_ENTRIES]


def read_changelog(project_root: Path, limit: int = _MAX_ENTRIES) -> dict[str, Any]:
    path = project_root / "CHANGELOG.md"
    if not path.is_file():
        return {"entries": [], "available": False, "path": "CHANGELOG.md"}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {"entries": [], "available": False, "path": "CHANGELOG.md"}
    return {
        "entries": parse_changelog(text)[:limit],
        "available": True,
        "path": "CHANGELOG.md",
    }

"""Exception logging helper for the Host Plane.

Background tasks and request handlers frequently need to swallow an exception so a
single failure does not take down the caller. Swallowing it silently hides real
faults (a broken DB write, a dropped WebSocket, an unreachable gateway), so every
such site should funnel through :func:`log_exception` instead of a bare ``pass``.

Thread safety: writes go through the stdlib ``logging`` module. Each ``Handler``
owns a lock, so concurrent calls from different threads never interleave partial
lines. No custom ``print`` + ``threading.Lock`` is needed.
"""

from __future__ import annotations

import logging
import re
import sys
import traceback

_LOGGER_NAME = "jinghong.exceptions"
_TRACEBACK_FRAMES = 6
_MAX_TRACEBACK_CHARS = 2000
_MAX_TRACEBACK_LINE_CHARS = 200
_MAX_MSG_CHARS = 200

# Patterns that commonly leak credentials inside exception text (httpx/urllib
# errors often embed the full URL, including user:pass@ or a query-string key).
_SECRET_REPLACERS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"), r"\1[redacted]"),
    (
        re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|token|password|passwd|secret|\bkey)=)[^&\s\"']+"),
        r"\1[redacted]",
    ),
    (re.compile(r"(?i)(//[^/\s:@]+:)[^@\s/]+(@)"), r"\1[redacted]\2"),
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}"), "[redacted]"),
)


class _StderrHandler(logging.Handler):
    """Write to whatever ``sys.stderr`` is at emit time.

    Resolving the stream lazily (instead of binding it at import) keeps output
    capturable by pytest's ``capsys``/``capfd`` and correct after a stream swap.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = sys.stderr
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:  # never let logging itself raise into the caller
            self.handleError(record)


def _logger() -> logging.Logger:
    logger = logging.getLogger(_LOGGER_NAME)
    if not logger.handlers:
        handler = _StderrHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.ERROR)
        logger.propagate = False
    return logger


def _redact(text: str) -> str:
    for pattern, replacement in _SECRET_REPLACERS:
        text = pattern.sub(replacement, text)
    return text


def _short_traceback(exc: BaseException | None) -> str:
    if exc is None:
        text = traceback.format_exc(limit=_TRACEBACK_FRAMES)
    else:
        text = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__, limit=_TRACEBACK_FRAMES)
        )
    # The final frame repeats `str(exc)` verbatim, so the message-level truncation
    # and redaction above are not enough: sanitize the rendered traceback too.
    lines = [_redact(line)[:_MAX_TRACEBACK_LINE_CHARS] for line in text.splitlines()]
    text = "\n".join(lines).rstrip()
    if len(text) > _MAX_TRACEBACK_CHARS:
        text = text[:_MAX_TRACEBACK_CHARS] + "\n… (traceback truncated)"
    return text


def log_exception(context: str, exc: BaseException | None = None) -> str:
    """Log an exception to stderr and return the formatted text.

    Args:
        context: Where it happened, e.g. ``"EventHub._safe_send"``.
        exc: The exception. Omit it inside an ``except`` block to let
            ``traceback.format_exc()`` pick up the active one.

    Returns:
        The full message (header + short traceback), useful for surfacing a
        truncated reason to the caller while keeping the detail in the log.

    Messages are truncated to 200 chars and credential-shaped fragments are
    redacted before anything is written.
    """
    if exc is None:
        exc = sys.exc_info()[1]
    exc_type = type(exc).__name__ if exc is not None else "Exception"
    raw_msg = str(exc) if exc is not None else "unknown error"
    msg = _redact(raw_msg)
    if len(msg) > _MAX_MSG_CHARS:
        msg = msg[:_MAX_MSG_CHARS] + "…"

    header = f"[jinghong][{context}] {exc_type}: {msg}"
    detail = f"{header}\n{_short_traceback(exc)}"
    _logger().error(detail)
    return detail

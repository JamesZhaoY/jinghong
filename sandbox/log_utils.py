"""Exception logging helper for the Sandbox Plane.

The sandbox deliberately swallows exceptions in cleanup paths — a browser that is
already gone, a process group that already exited — because those must never abort a
caller mid-teardown. Swallowing them *silently* is a different matter: a failed HAR
flush or a dead REA child currently leaves no trace anywhere, so the only symptom is
missing evidence with no explanation.

Route every such site through :func:`log_exception` unless the branch is a genuine
no-op (``unlink(missing_ok=True)``, killing an already-dead pid). For those, keep the
``except ...: pass`` and say why in a comment.

Mirrors ``host/log_utils.py`` but stays dependency-free: the sandbox image is shipped
separately and must not import from the host package.
"""

from __future__ import annotations

import logging
import re
import sys
import traceback

_LOGGER_NAME = "jinghong.sandbox.exceptions"
_TRACEBACK_FRAMES = 5
_MAX_TRACEBACK_CHARS = 1500
_MAX_TRACEBACK_LINE_CHARS = 200
_MAX_MSG_CHARS = 200

# URLs and RPC bodies in this image carry proxy credentials and API keys. Exceptions
# from httpx/playwright embed them verbatim, so scrub before writing.
_SECRET_REPLACERS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"), r"\1[redacted]"),
    (
        re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|token|password|passwd|secret)=)[^&\s\"']+"),
        r"\1[redacted]",
    ),
    (re.compile(r"(?i)(//[^/\s:@]+:)[^@\s/]+(@)"), r"\1[redacted]\2"),
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}"), "[redacted]"),
)


class _StderrHandler(logging.Handler):
    """Resolve ``sys.stderr`` at emit time so captured output stays capturable."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stderr.write(self.format(record) + "\n")
            sys.stderr.flush()
        except Exception:  # never let logging raise into a cleanup path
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
    lines = [_redact(line)[:_MAX_TRACEBACK_LINE_CHARS] for line in text.splitlines()]
    text = "\n".join(lines).rstrip()
    if len(text) > _MAX_TRACEBACK_CHARS:
        text = text[:_MAX_TRACEBACK_CHARS] + "\n… (traceback truncated)"
    return text


def log_exception(context: str, exc: BaseException | None = None) -> str:
    """Log an exception to stderr and return the formatted text.

    Args:
        context: Where it happened, e.g. ``"CamoufoxManager._close_unlocked"``.
        exc: The exception. Omit it inside an ``except`` block to let
            ``traceback.format_exc()`` pick up the active one.

    Returns:
        The message written, so a caller that also surfaces a failure reason to the
        host does not have to format it twice.
    """
    if exc is None:
        exc = sys.exc_info()[1]
    exc_type = type(exc).__name__ if exc is not None else "Exception"
    raw_msg = str(exc) if exc is not None else "unknown error"
    msg = _redact(raw_msg)
    if len(msg) > _MAX_MSG_CHARS:
        msg = msg[:_MAX_MSG_CHARS] + "…"

    header = f"[jinghong-sandbox][{context}] {exc_type}: {msg}"
    detail = f"{header}\n{_short_traceback(exc)}"
    _logger().error(detail)
    return detail

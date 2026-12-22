"""WebSocket event fan-out hub for the Host web console."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import WebSocket

from .log_utils import log_exception


class EventHub:
    """Broadcasts live agent and system events to connected Web Console tabs."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        if not self.clients or self._loop is None:
            return
        msg = json.dumps({"event": event_type, "data": data}, ensure_ascii=False)
        for ws in list(self.clients):
            self._loop.create_task(self._safe_send(ws, msg))

    async def _safe_send(self, ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception as exc:
            self.clients.discard(ws)
            log_exception("EventHub._safe_send: ws.send_text", exc)

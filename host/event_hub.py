"""WebSocket event fan-out hub with per-client ordered queues, backpressure coalescing, and replay."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from typing import Any

from fastapi import WebSocket

from .log_utils import log_exception

_DROPPABLE_EVENTS = frozenset({"assistant_delta", "reasoning_delta", "browser_preview", "browser_frame", "browser_action"})


def _is_droppable(event_type: str, data: dict[str, Any] | None = None) -> bool:
    if event_type == "browser_action":
        return not (isinstance(data, dict) and data.get("active") is False)
    if event_type in _DROPPABLE_EVENTS:
        return True
    if event_type == "agent_event" and isinstance(data, dict):
        kind = str(data.get("kind") or "")
        if kind == "browser_action":
            return data.get("active") is not False
        if kind in _DROPPABLE_EVENTS:
            return True
    return False


class _ClientQueue:
    """Bounded per-client FIFO queue that evicts only droppable frames under backpressure."""

    __slots__ = ("maxsize", "_items", "_not_empty", "_closed")

    def __init__(self, maxsize: int) -> None:
        self.maxsize = max(1, int(maxsize))
        self._items: deque[tuple[bool, str]] = deque()
        self._not_empty = asyncio.Event()
        self._closed = False

    def __len__(self) -> int:
        return len(self._items)

    def put_nowait(self, droppable: bool, msg: str) -> bool:
        """Enqueue a frame without losing critical events.

        Returns False only when the queue is full of non-droppable critical frames,
        signaling that the slow consumer must be disconnected so it reconnects & resyncs.
        """
        if self._closed:
            return False
        if len(self._items) < self.maxsize:
            self._items.append((droppable, msg))
            self._not_empty.set()
            return True
        if droppable:
            return True
        # Queue is full and incoming frame is critical: evict the oldest droppable frame first.
        evicted = False
        kept: deque[tuple[bool, str]] = deque()
        for item_droppable, item_msg in self._items:
            if not evicted and item_droppable:
                evicted = True
                continue
            kept.append((item_droppable, item_msg))
        if not evicted:
            return False
        kept.append((False, msg))
        self._items = kept
        self._not_empty.set()
        return True

    def close(self) -> None:
        self._closed = True
        self._not_empty.set()

    async def get(self) -> str | None:
        while not self._items:
            if self._closed:
                return None
            self._not_empty.clear()
            await self._not_empty.wait()
        _, msg = self._items.popleft()
        if not self._items and not self._closed:
            self._not_empty.clear()
        return msg


class EventHub:
    """Broadcasts live agent and system events to connected Web Console tabs safely and in order."""

    def __init__(self, *, client_queue_size: int = 512, replay_size: int = 1024) -> None:
        self.clients: set[WebSocket] = set()
        self._queues: dict[WebSocket, _ClientQueue] = {}
        self._senders: dict[WebSocket, asyncio.Task[Any]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client_queue_size = max(32, int(client_queue_size))
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._replay: deque[tuple[int, str, str]] = deque(maxlen=max(32, int(replay_size)))
        self._pending_fanout: deque[tuple[bool, str]] = deque()
        self._drain_scheduled = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def current_seq(self) -> int:
        with self._seq_lock:
            return self._seq

    def register(self, ws: WebSocket) -> None:
        """Attach a connected WebSocket with its own ordered sender task."""
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
                self._loop = loop
            except RuntimeError:
                self.clients.add(ws)
                return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # Flush any pre-registration cross-thread events before attaching the new client.
            self._drain_pending_on_loop()
        self.clients.add(ws)
        q = _ClientQueue(maxsize=self._client_queue_size)
        self._queues[ws] = q
        self._senders[ws] = loop.create_task(self._sender_loop(ws, q))

    def unregister(self, ws: WebSocket) -> None:
        self.clients.discard(ws)
        q = self._queues.pop(ws, None)
        task = self._senders.pop(ws, None)
        if q is not None:
            q.close()
        if task is not None and not task.done():
            task.cancel()

    def replay_since(self, since_seq: int) -> list[str]:
        """Return serialized non-ephemeral frames strictly newer than `since_seq`."""
        try:
            floor = int(since_seq)
        except (TypeError, ValueError):
            return []
        if floor <= 0:
            return []
        with self._seq_lock:
            return [payload for seq, _ev, payload in self._replay if seq > floor]

    def replay_to_client(self, ws: WebSocket, since_seq: int) -> None:
        """Replay missed critical events to a reconnecting client, or request a full resync on gap/overflow."""
        if ws not in self.clients:
            return
        try:
            floor = int(since_seq)
        except (TypeError, ValueError):
            return
        if floor <= 0:
            return
        q = self._queues.get(ws)
        if q is None:
            return
        with self._seq_lock:
            cur_seq = self._seq
            oldest_seq = self._replay[0][0] if self._replay else cur_seq
            has_gap = floor > cur_seq or (bool(self._replay) and floor < oldest_seq - 1)
            payloads = [payload for seq, _ev, payload in self._replay if seq > floor] if not has_gap else []
        available_slots = max(0, q.maxsize - len(q))
        # Never enqueue more synchronous replay frames than the client's send queue can hold —
        # otherwise the connection closes with 1013 before sending anything, causing a reconnect loop.
        if has_gap or len(payloads) > available_slots:
            reason = "replay_gap" if has_gap else "replay_overflow"
            resync_msg = json.dumps(
                {
                    "event": "resync_required",
                    "data": {
                        "since_seq": floor,
                        "current_seq": cur_seq,
                        "reason": reason,
                        "pending_count": len(payloads),
                    },
                    "hub_seq": cur_seq,
                },
                ensure_ascii=False,
            )
            self._enqueue_for_client(ws, q, False, resync_msg)
            return
        for payload in payloads:
            if ws not in self.clients:
                break
            self._enqueue_for_client(ws, q, False, payload)

    def send_direct(self, ws: WebSocket, event_type: str, data: dict[str, Any]) -> None:
        """Enqueue a control frame (e.g. pong) for a single client preserving ordering."""
        if ws not in self.clients:
            return
        msg = json.dumps({"event": event_type, "data": data}, ensure_ascii=False)
        q = self._queues.get(ws)
        if q is not None:
            self._enqueue_for_client(ws, q, _is_droppable(event_type, data), msg)
        elif self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.create_task, self._safe_send(ws, msg))

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        droppable = _is_droppable(event_type, data)
        loop = self._loop
        has_live_loop = loop is not None and not loop.is_closed()
        need_schedule = False
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
            msg = json.dumps({"event": event_type, "data": data, "hub_seq": seq}, ensure_ascii=False)
            if not droppable:
                self._replay.append((seq, event_type, msg))
            if self.clients and has_live_loop:
                self._pending_fanout.append((droppable, msg))
                if not self._drain_scheduled:
                    self._drain_scheduled = True
                    need_schedule = True
        if not self.clients or not has_live_loop:
            return
        assert loop is not None
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._drain_pending_on_loop()
        elif need_schedule:
            try:
                loop.call_soon_threadsafe(self._drain_pending_on_loop)
            except RuntimeError:
                with self._seq_lock:
                    self._drain_scheduled = False

    def _drain_pending_on_loop(self) -> None:
        while True:
            with self._seq_lock:
                if not self._pending_fanout:
                    self._drain_scheduled = False
                    return
                batch = list(self._pending_fanout)
                self._pending_fanout.clear()
            for droppable, msg in batch:
                self._fanout_on_loop(droppable, msg)

    def _fanout_on_loop(self, droppable: bool, msg: str) -> None:
        for ws in list(self.clients):
            q = self._queues.get(ws)
            if q is not None:
                self._enqueue_for_client(ws, q, droppable, msg)
            elif self._loop is not None and not self._loop.is_closed():
                # Backward-compatible fallback if a test adds a socket directly to `hub.clients`.
                self._loop.create_task(self._safe_send(ws, msg))

    def _enqueue_for_client(
        self,
        ws: WebSocket,
        q: _ClientQueue,
        droppable: bool,
        msg: str,
    ) -> None:
        if q.put_nowait(droppable, msg):
            return
        # Queue is saturated exclusively with undelivered critical events: never drop a critical
        # frame silently — disconnect the slow consumer so the frontend reconnects and resyncs.
        self.unregister(ws)
        self._close_socket_soon(ws, code=1013)

    def _close_socket_soon(self, ws: WebSocket, *, code: int = 1011) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def _do_close() -> None:
            try:
                await ws.close(code=code)
            except TypeError:
                try:
                    await ws.close()
                except Exception:
                    pass
            except Exception:
                pass

        try:
            loop.create_task(_do_close())
        except Exception:
            pass

    async def _sender_loop(self, ws: WebSocket, q: _ClientQueue) -> None:
        try:
            while True:
                msg = await q.get()
                if msg is None:
                    break
                await ws.send_text(msg)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.clients.discard(ws)
            self._queues.pop(ws, None)
            self._senders.pop(ws, None)
            log_exception("EventHub._sender_loop: ws.send_text", exc)
            try:
                await ws.close(code=1011)
            except Exception:
                pass

    async def _safe_send(self, ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception as exc:
            self.clients.discard(ws)
            log_exception("EventHub._safe_send: ws.send_text", exc)

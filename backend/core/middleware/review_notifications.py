"""In-process notification bus for background-review results.

Background reviews run in fire-and-forget asyncio tasks, but the SSE
stream is the only channel the user sees. This module keeps a per-thread
deque of notifications produced by review tasks so the chat router can
flush them out before closing the stream.

Notifications are tiny dicts; we never store full conversations.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Any, Deque


class ReviewNotificationBus:
    """Thread-safe per-thread notification buffer.

    The chat router calls ``drain(thread_id)`` at end-of-stream to pull
    everything pending for that thread. The middleware calls
    ``publish(thread_id, payload)`` from any thread/event loop.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buf: dict[str, Deque[dict[str, Any]]] = {}

    def publish(self, thread_id: str, payload: dict[str, Any]) -> None:
        if not thread_id:
            return
        with self._lock:
            self._buf.setdefault(thread_id, deque(maxlen=20)).append(payload)

    def drain(self, thread_id: str) -> list[dict[str, Any]]:
        if not thread_id:
            return []
        with self._lock:
            queue = self._buf.pop(thread_id, None)
            return list(queue) if queue else []

    def peek(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            queue = self._buf.get(thread_id)
            return list(queue) if queue else []


_bus = ReviewNotificationBus()


def get_review_bus() -> ReviewNotificationBus:
    return _bus

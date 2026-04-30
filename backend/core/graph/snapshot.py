"""Frozen snapshot helper (self-evolution v1, Phase 6).

A session — identified by ``thread_id`` — sees the *same* memory context
for its entire lifetime. The snapshot is built once on the first node
visit and cached in-process for that thread. Mid-session writes
(via memory_write or background-review) hit disk but do **not** mutate
the cached snapshot, so:

* The checkpointer's prefix remains cacheable on the LLM side.
* The agent doesn't get confused by a system prompt that grows turn
  over turn.
* The next session picks up the freshly persisted facts on its first
  load.

The cache is intentionally small (one entry per thread) and process-
wide. Threads that haven't been seen for a while can be evicted with
``clear_snapshot``.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FrozenSnapshot:
    """Immutable view of memory + skills at the start of a session."""
    memory_prompt: str
    fact_count: int
    perspectives: dict[str, int] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_prompt": self.memory_prompt,
            "fact_count": self.fact_count,
            "perspectives": dict(self.perspectives),
            "created_at": self.created_at,
        }


class SnapshotCache:
    """Per-thread frozen snapshot store, thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, FrozenSnapshot] = {}

    def get_or_build(self, thread_id: str, builder) -> FrozenSnapshot:
        if not thread_id:
            return builder()
        with self._lock:
            cached = self._cache.get(thread_id)
            if cached is not None:
                return cached
        # Build outside the lock: builders may do disk I/O.
        snap = builder()
        with self._lock:
            # Race: another thread may have stored one in the meantime.
            existing = self._cache.get(thread_id)
            if existing is not None:
                return existing
            self._cache[thread_id] = snap
            return snap

    def clear_snapshot(self, thread_id: str) -> None:
        with self._lock:
            self._cache.pop(thread_id, None)

    def clear_all(self) -> None:
        with self._lock:
            self._cache.clear()

    def peek(self, thread_id: str) -> FrozenSnapshot | None:
        with self._lock:
            return self._cache.get(thread_id)


_cache = SnapshotCache()


def get_snapshot_cache() -> SnapshotCache:
    return _cache


def build_memory_snapshot(memory_engine) -> FrozenSnapshot:
    """Pull a fresh prompt+counts from ``memory_engine`` and freeze it."""
    from datetime import datetime
    prompt = memory_engine.inject()
    facts = memory_engine.get_facts()
    perspectives: dict[str, int] = {}
    for f in facts:
        perspectives[getattr(f, "perspective", "env")] = (
            perspectives.get(getattr(f, "perspective", "env"), 0) + 1
        )
    return FrozenSnapshot(
        memory_prompt=prompt,
        fact_count=len(facts),
        perspectives=perspectives,
        created_at=datetime.now().isoformat(),
    )

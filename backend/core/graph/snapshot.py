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

H6: the cache is bounded by an LRU with ``maxsize=128`` so a long-running
server can't grow unbounded as new ``thread_id`` values are minted, and
a poisoned snapshot can't lock out a session forever — the chat router
calls ``clear_snapshot`` explicitly at session end.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


# Default LRU capacity. Realistic worst case: an active server keeps
# this many concurrent thread snapshots resident; everything older
# falls out. Override only via the test entry-point.
DEFAULT_SNAPSHOT_CACHE_SIZE = 128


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
    """Per-thread frozen snapshot store, thread-safe and LRU-bounded.

    Eviction policy is plain LRU (most-recently-touched stays resident).
    No TTL — a stale entry is fine as long as fresher entries are
    pushing it out, and the chat router explicitly clears entries at
    session end so we don't depend on traffic for cleanup.
    """

    def __init__(self, maxsize: int = DEFAULT_SNAPSHOT_CACHE_SIZE) -> None:
        if maxsize <= 0:
            raise ValueError("maxsize must be > 0")
        self._lock = threading.Lock()
        self._cache: "OrderedDict[str, FrozenSnapshot]" = OrderedDict()
        self._maxsize = maxsize

    def _touch(self, thread_id: str) -> FrozenSnapshot | None:
        snap = self._cache.get(thread_id)
        if snap is not None:
            self._cache.move_to_end(thread_id)
        return snap

    def _store(self, thread_id: str, snap: FrozenSnapshot) -> None:
        self._cache[thread_id] = snap
        self._cache.move_to_end(thread_id)
        while len(self._cache) > self._maxsize:
            # popitem(last=False) drops the LEAST recently used entry.
            self._cache.popitem(last=False)

    def get_or_build(self, thread_id: str, builder) -> FrozenSnapshot:
        if not thread_id:
            return builder()
        with self._lock:
            cached = self._touch(thread_id)
            if cached is not None:
                return cached
        # Build outside the lock: builders may do disk I/O.
        snap = builder()
        with self._lock:
            # Race: another thread may have stored one in the meantime.
            existing = self._touch(thread_id)
            if existing is not None:
                return existing
            self._store(thread_id, snap)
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

    def __len__(self) -> int:  # for test introspection
        with self._lock:
            return len(self._cache)


_cache = SnapshotCache()


def clear_snapshot(thread_id: str) -> None:
    """Module-level shortcut so callers don't have to grab the singleton.

    Used by the chat router at end-of-stream to release the snapshot
    once a session's HTTP turn is finished. Mid-session writes already
    bypass the cache, so dropping the entry just frees the prompt
    string for GC.
    """
    _cache.clear_snapshot(thread_id)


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

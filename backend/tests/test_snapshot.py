"""Tests for the frozen-snapshot cache (self-evolution v1, Phase 6).

The cache is what protects the LLM-side prefix cache and keeps
memory_context stable across all turns of a single conversation. Two
properties matter:

1. Same thread reuses the same snapshot.
2. Mid-session writes to memory do **not** mutate the cached snapshot.
"""
from __future__ import annotations

import pytest

from core.graph.snapshot import (
    FrozenSnapshot,
    SnapshotCache,
    build_memory_snapshot,
    get_snapshot_cache,
)
from core.memory.engine import MemoryEngine


def _make_snapshot(prompt="hello") -> FrozenSnapshot:
    return FrozenSnapshot(
        memory_prompt=prompt,
        fact_count=1,
        perspectives={"env": 1},
        created_at="2026-04-30T00:00:00",
    )


class TestSnapshotCache:
    def test_get_or_build_caches(self):
        cache = SnapshotCache()
        calls = []

        def builder():
            calls.append(1)
            return _make_snapshot()

        a = cache.get_or_build("t1", builder)
        b = cache.get_or_build("t1", builder)
        assert a is b
        assert len(calls) == 1

    def test_per_thread(self):
        cache = SnapshotCache()
        a = cache.get_or_build("t1", lambda: _make_snapshot("A"))
        b = cache.get_or_build("t2", lambda: _make_snapshot("B"))
        assert a.memory_prompt == "A"
        assert b.memory_prompt == "B"

    def test_clear_snapshot_drops(self):
        cache = SnapshotCache()
        cache.get_or_build("t1", lambda: _make_snapshot("X"))
        cache.clear_snapshot("t1")
        rebuilt = cache.get_or_build("t1", lambda: _make_snapshot("Y"))
        assert rebuilt.memory_prompt == "Y"

    def test_singleton_shared(self):
        a = get_snapshot_cache()
        b = get_snapshot_cache()
        assert a is b


# ---------------------------------------------------------------------------
# H6 — LRU bound + module-level clear_snapshot helper
# ---------------------------------------------------------------------------


class TestLRUEviction:
    def test_evicts_least_recently_used_when_over_capacity(self):
        cache = SnapshotCache(maxsize=3)
        for tid in ("a", "b", "c"):
            cache.get_or_build(tid, lambda t=tid: _make_snapshot(t))
        # Touch "a" so it becomes most recent; "b" is now LRU.
        cache.get_or_build("a", lambda: _make_snapshot("a"))
        # Insert a fourth — "b" should be evicted, not "a".
        cache.get_or_build("d", lambda: _make_snapshot("d"))
        assert cache.peek("b") is None
        assert cache.peek("a") is not None
        assert cache.peek("c") is not None
        assert cache.peek("d") is not None
        assert len(cache) == 3

    def test_maxsize_must_be_positive(self):
        import pytest
        with pytest.raises(ValueError):
            SnapshotCache(maxsize=0)

    def test_default_capacity_bounded(self):
        from core.graph.snapshot import DEFAULT_SNAPSHOT_CACHE_SIZE
        cache = SnapshotCache()
        for i in range(DEFAULT_SNAPSHOT_CACHE_SIZE + 50):
            cache.get_or_build(f"thread-{i}", lambda i=i: _make_snapshot(f"p{i}"))
        assert len(cache) == DEFAULT_SNAPSHOT_CACHE_SIZE

    def test_module_clear_snapshot_helper(self):
        from core.graph.snapshot import clear_snapshot as module_clear
        cache = get_snapshot_cache()
        cache.get_or_build("clear-me", lambda: _make_snapshot("X"))
        assert cache.peek("clear-me") is not None
        module_clear("clear-me")
        assert cache.peek("clear-me") is None


class TestBuildSnapshot:
    def test_uses_engine_inject(self, tmp_path):
        engine = MemoryEngine(storage_path=tmp_path, min_confidence=0.5)
        engine.write_fact("env", "项目使用 uv", confidence=0.9)
        engine.write_fact("user", "用户偏好中文", confidence=0.9)
        snap = build_memory_snapshot(engine)
        assert "## Environment Memory" in snap.memory_prompt
        assert "## User Profile" in snap.memory_prompt
        assert snap.fact_count == 2
        assert snap.perspectives["env"] == 1
        assert snap.perspectives["user"] == 1

    def test_snapshot_immutable(self):
        snap = _make_snapshot()
        with pytest.raises(Exception):
            snap.memory_prompt = "tampered"  # type: ignore[misc]


class TestFreezeBehaviour:
    def test_writes_after_snapshot_do_not_change_prompt(self, tmp_path):
        """The whole point of Phase 6 — once snapshotted, mid-session
        writes hit disk but the cached prompt stays stable."""
        engine = MemoryEngine(storage_path=tmp_path, min_confidence=0.5)
        engine.write_fact("env", "first fact only", confidence=0.9)
        cache = SnapshotCache()
        cache.get_or_build("t-freeze", lambda: build_memory_snapshot(engine))

        # Now write something new mid-session.
        engine.write_fact("env", "later fact added mid-session", confidence=0.9)

        snap = cache.get_or_build("t-freeze",
                                  lambda: build_memory_snapshot(engine))
        # The cached snapshot must still reflect the original state.
        assert "first fact only" in snap.memory_prompt
        assert "later fact" not in snap.memory_prompt

        # But the engine's live inject() does see the new fact.
        live = engine.inject()
        assert "later fact" in live

        # Once we clear, the next get sees the latest.
        cache.clear_snapshot("t-freeze")
        fresh = cache.get_or_build("t-freeze",
                                   lambda: build_memory_snapshot(engine))
        assert "later fact" in fresh.memory_prompt

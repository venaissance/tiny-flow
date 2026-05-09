"""Tests for BackgroundReviewMiddleware (self-evolution v1).

We focus on bookkeeping logic rather than the actual review LLM call:
the spawner is injected so we can assert exactly which reviews get
triggered and with which payload. Two integration-leaning tests cover
the notification bus and the chat-stream wiring.
"""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from core.middleware.background_review import BackgroundReviewMiddleware
from core.middleware.review_notifications import (
    ReviewNotificationBus,
    get_review_bus,
)
from core.middleware.review_prompts import format_snapshot


class _RecordingSpawner:
    """Drop-in replacement for the real ``_spawn_review`` so we can verify
    *what* would have been launched without hitting an LLM."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, *, snapshot, review_memory, review_skills, metadata):
        self.calls.append({
            "snapshot_len": len(snapshot),
            "review_memory": review_memory,
            "review_skills": review_skills,
            "thread_id": metadata.get("thread_id"),
        })


def _state(thread_id="t1", n_messages=5):
    return {
        "messages": [HumanMessage(content=f"msg-{i}") for i in range(n_messages)],
        "metadata": {"thread_id": thread_id},
    }


# ---------------------------------------------------------------------------
# Counter logic
# ---------------------------------------------------------------------------


class TestCounters:
    def test_memory_nudge_after_n_turns(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=3, skill_nudge_iters=999,
                                        spawner=spawner)
        for _ in range(2):
            mw.after_node(_state(), "respond", {})
        assert spawner.calls == []  # below threshold
        mw.after_node(_state(), "respond", {})
        assert len(spawner.calls) == 1
        assert spawner.calls[0]["review_memory"] is True
        assert spawner.calls[0]["review_skills"] is False
        # Counter resets after firing.
        for _ in range(2):
            mw.after_node(_state(), "respond", {})
        assert len(spawner.calls) == 1

    def test_skill_nudge_after_n_iters(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=999, skill_nudge_iters=2,
                                        spawner=spawner)
        mw.after_node(_state(), "execute", {})
        assert spawner.calls == []
        mw.after_node(_state(), "dispatch", {})
        assert len(spawner.calls) == 1
        assert spawner.calls[0]["review_memory"] is False
        assert spawner.calls[0]["review_skills"] is True

    def test_unrelated_nodes_do_not_count(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1,
                                        spawner=spawner)
        # router/plan/merge/skill_node should not trigger a review.
        for node in ("router", "plan", "merge", "skill_node"):
            mw.after_node(_state(), node, {})
        assert spawner.calls == []

    def test_per_thread_isolation(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=2, skill_nudge_iters=999,
                                        spawner=spawner)
        # Thread A: only one turn so far.
        mw.after_node(_state(thread_id="a"), "respond", {})
        # Thread B: hits threshold first.
        mw.after_node(_state(thread_id="b"), "respond", {})
        mw.after_node(_state(thread_id="b"), "respond", {})
        assert len(spawner.calls) == 1
        assert spawner.calls[0]["thread_id"] == "b"

    def test_both_pass_when_thresholds_met(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1,
                                        spawner=spawner)
        mw.after_node(_state(), "respond", {})
        # First respond fires memory review only.
        assert spawner.calls[-1]["review_memory"] is True
        assert spawner.calls[-1]["review_skills"] is False
        mw.after_node(_state(), "execute", {})
        # Now skill review fires.
        assert spawner.calls[-1]["review_skills"] is True

    def test_empty_messages_short_circuits(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=999,
                                        spawner=spawner)
        state = _state(n_messages=0)
        mw.after_node(state, "respond", {})
        assert spawner.calls == []  # nothing to review

    def test_failing_spawner_swallowed(self):
        def boom(**_):
            raise RuntimeError("spawn boom")
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1,
                                        spawner=boom)
        # Must not propagate.
        out = mw.after_node(_state(), "respond", {"answer": 1})
        assert out == {"answer": 1}


# ---------------------------------------------------------------------------
# Tally helper
# ---------------------------------------------------------------------------


class _StubToolMessage:
    def __init__(self, name: str, content: str):
        self.name = name
        self.content = content


class TestTally:
    def test_counts_successful_writes(self):
        mw = BackgroundReviewMiddleware()
        result = {
            "messages": [
                _StubToolMessage("memory_write", '{"status": "ok"}'),
                _StubToolMessage("memory_write", '{"status": "rejected"}'),
                _StubToolMessage("memory_write", '{"status": "ok"}'),
            ]
        }
        out = mw._tally(result, "memory")
        assert out == {"memories_added": 2}

    def test_counts_pending_skills(self):
        mw = BackgroundReviewMiddleware()
        result = {
            "messages": [
                _StubToolMessage("skill_create", '{"status": "pending"}'),
                _StubToolMessage("skill_create", '{"status": "refused"}'),
            ]
        }
        out = mw._tally(result, "skill")
        assert out == {"skills_proposed": 1}


# ---------------------------------------------------------------------------
# Notification bus
# ---------------------------------------------------------------------------


class TestNotificationBus:
    def test_publish_drain(self):
        bus = ReviewNotificationBus()
        bus.publish("t1", {"type": "review_complete", "memories_added": 2})
        bus.publish("t1", {"type": "review_complete", "memories_added": 0,
                           "skills_proposed": 1})
        drained = bus.drain("t1")
        assert len(drained) == 2
        # After drain it's empty.
        assert bus.drain("t1") == []

    def test_isolated_threads(self):
        bus = ReviewNotificationBus()
        bus.publish("a", {"k": 1})
        bus.publish("b", {"k": 2})
        assert bus.drain("a") == [{"k": 1}]
        assert bus.drain("b") == [{"k": 2}]

    def test_singleton_bus_is_process_wide(self):
        bus1 = get_review_bus()
        bus2 = get_review_bus()
        assert bus1 is bus2


# ---------------------------------------------------------------------------
# Snapshot formatter
# ---------------------------------------------------------------------------


class TestSnapshot:
    def test_format_picks_last_n(self):
        msgs = [HumanMessage(content=f"q{i}") for i in range(30)]
        out = format_snapshot(msgs, max_messages=5)
        assert "q29" in out and "q25" in out and "q24" not in out

    def test_handles_ai_messages(self):
        msgs = [HumanMessage(content="hi"), AIMessage(content="hello")]
        out = format_snapshot(msgs)
        assert "User: hi" in out
        assert "Assistant: hello" in out

    def test_truncates_long_messages(self):
        long = "x" * 5000
        msgs = [HumanMessage(content=long)]
        out = format_snapshot(msgs, max_chars_per_msg=100)
        assert len(out) < 200


# ---------------------------------------------------------------------------
# Real asyncio spawn smoke test (no LLM)
# ---------------------------------------------------------------------------


class TestSpawnSmoke:
    @pytest.mark.asyncio
    async def test_spawn_outside_loop_is_safe(self):
        # Outside a running loop, _spawn_review should return without
        # raising. We hit the default spawner here.
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=999)
        # This call is inside an asyncio test so a loop *is* running, but
        # we monkeypatch ainvoke to make it a true no-op.
        async def noop_runner(**_):
            return None
        mw._run_review = noop_runner  # type: ignore[assignment]
        mw._spawn_review(snapshot=[HumanMessage(content="hi")],
                         review_memory=True, review_skills=False,
                         metadata={"thread_id": "smoke"})
        # Yield once so the inner task can complete.
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# H5 — concurrency cap on review LLM calls
# ---------------------------------------------------------------------------


class TestReviewConcurrencyCap:
    @pytest.mark.asyncio
    async def test_semaphore_caps_concurrent_runs(self, monkeypatch):
        """Five concurrent _run_review calls should never have more than
        FLOW_REVIEW_CONCURRENCY (default 2) bodies executing at once."""
        # Reset the lazy semaphore so we bind to this test's loop with
        # a known limit.
        from core.middleware import background_review as br

        monkeypatch.setattr(br, "_review_sem", None)
        monkeypatch.setattr(br, "_REVIEW_CONCURRENCY", 2)

        active = 0
        peak = 0
        lock = asyncio.Lock()

        async def fake_ainvoke(*_a, **_kw):
            nonlocal active, peak
            async with lock:
                active += 1
                peak = max(peak, active)
            await asyncio.sleep(0.05)
            async with lock:
                active -= 1
            return {"messages": []}

        # Build a real middleware but stub out the LLM/agent path. We
        # patch create_react_agent and create_chat_model so _run_review
        # exercises the real semaphore-wrapping body.
        class _StubAgent:
            ainvoke = staticmethod(fake_ainvoke)

        class _StubLLM:
            pass

        from core.models import factory as factory_mod
        monkeypatch.setattr(factory_mod, "create_chat_model",
                            lambda **_kw: _StubLLM())
        try:
            from langgraph import prebuilt as lg_prebuilt
            monkeypatch.setattr(lg_prebuilt, "create_react_agent",
                                lambda *_a, **_kw: _StubAgent())
        except ImportError:
            pytest.skip("langgraph.prebuilt not installed")

        mw = BackgroundReviewMiddleware()
        snapshot = [HumanMessage(content="hi")]
        await asyncio.gather(*[
            mw._run_review(
                snapshot=snapshot,
                review_memory=True,
                review_skills=False,
                metadata={"thread_id": f"t{i}"},
            )
            for i in range(5)
        ])
        assert peak <= 2, f"semaphore breached: peak concurrency was {peak}"


# ---------------------------------------------------------------------------
# H7 — explicit recursion guard
# ---------------------------------------------------------------------------


class TestRecursionGuard:
    def test_review_metadata_short_circuits(self):
        """If the metadata is tagged source=background_review, the
        middleware must not bump counters or schedule a new review."""
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1,
                                        spawner=spawner)
        state = {
            "messages": [HumanMessage(content="hi")],
            "metadata": {"thread_id": "t", "source": "background_review"},
        }
        for _ in range(5):
            mw.after_node(state, "respond", {})
        assert spawner.calls == []

    def test_in_review_state_flag_short_circuits(self):
        spawner = _RecordingSpawner()
        mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1,
                                        spawner=spawner)
        state = {
            "messages": [HumanMessage(content="hi")],
            "metadata": {"thread_id": "t"},
            "_in_review": True,
        }
        mw.after_node(state, "respond", {})
        assert spawner.calls == []

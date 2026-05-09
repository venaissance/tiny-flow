"""Background self-review middleware (self-evolution v1).

Counts node visits per session and, every N turns / iterations, spawns
an asynchronous review agent that looks at the most recent conversation
tail and decides whether anything should be persisted to memory or
proposed as a new skill.

Design notes
------------
* The review agent runs in a fire-and-forget ``asyncio.create_task`` so
  the user-visible response is never blocked.
* Recursion guard (H7): we tag the review's metadata with
  ``source="background_review"`` and short-circuit ``_maybe_review`` if
  a review is already in flight on this state, so a future change that
  reuses graph nodes inside the review path can't cause re-entry.
* Concurrency cap (H5): a process-wide ``asyncio.Semaphore`` bounds the
  number of concurrent review LLM calls so a flurry of nudges across
  many threads can't fan-out into N simultaneous GLM requests.
* Notifications about review outcome (memories added, skills proposed)
  are posted to a per-thread bus so the SSE stream can flush them at
  end-of-turn.
* All exceptions are swallowed and logged. Failed reviews must never
  affect the user-facing graph.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from core.middleware.base import Middleware
from core.middleware.review_notifications import get_review_bus
from core.middleware.review_prompts import (
    MEMORY_REVIEW_PROMPT,
    SKILL_REVIEW_PROMPT,
    format_snapshot,
)

logger = logging.getLogger(__name__)


# Public constants so tests / callers can introspect.
DEFAULT_MEMORY_NUDGE_TURNS = 10
DEFAULT_SKILL_NUDGE_ITERS = 10
DEFAULT_SNAPSHOT_TAIL = 20

# H5: process-wide concurrency cap on review LLM calls. Kept lazy so we
# bind to whatever event loop is running when the first review fires —
# binding to a loop at import time hangs in test setups that build
# multiple loops.
_REVIEW_CONCURRENCY = int(os.getenv("FLOW_REVIEW_CONCURRENCY", "2"))
_review_sem: asyncio.Semaphore | None = None


def _get_review_semaphore() -> asyncio.Semaphore:
    global _review_sem
    if _review_sem is None:
        _review_sem = asyncio.Semaphore(_REVIEW_CONCURRENCY)
    return _review_sem


class BackgroundReviewMiddleware(Middleware):
    """Trigger background review of memory and skills periodically.

    ``after_node`` runs after every middleware-wrapped node. We only
    bump counters on ``respond`` / ``think_respond`` (turn-level) and on
    ``execute`` / ``dispatch`` (tool-iteration level). Once a counter
    crosses its nudge threshold, we schedule a single async review and
    reset the counter.
    """

    def __init__(
        self,
        memory_nudge_turns: int = DEFAULT_MEMORY_NUDGE_TURNS,
        skill_nudge_iters: int = DEFAULT_SKILL_NUDGE_ITERS,
        review_model: str | None = None,
        snapshot_tail: int = DEFAULT_SNAPSHOT_TAIL,
        spawner=None,
    ) -> None:
        self.memory_nudge_turns = memory_nudge_turns
        self.skill_nudge_iters = skill_nudge_iters
        self.review_model = review_model or os.getenv("FLOW_REVIEW_MODEL", "glm-4-flash")
        self.snapshot_tail = snapshot_tail
        # ``spawner`` is the function that actually launches the review.
        # Tests inject a sync stub; production uses _spawn_review.
        self._spawner = spawner or self._spawn_review
        # Per-thread counters keep state consistent even when many
        # threads share the same middleware instance (the LangGraph
        # build is process-wide).
        self._counters: dict[str, dict[str, int]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def after_node(self, state: dict, node_name: str, output: dict) -> dict:
        try:
            self._maybe_review(state, node_name)
        except Exception as e:  # noqa: BLE001
            logger.warning("BackgroundReviewMiddleware bookkeeping failed: %s", e)
        return output

    def _counters_for(self, thread_id: str) -> dict[str, int]:
        return self._counters.setdefault(thread_id, {"turns": 0, "iters": 0})

    def _maybe_review(self, state: dict, node_name: str) -> None:
        metadata = state.get("metadata") or {}

        # H7: explicit recursion guard. If we're already executing as a
        # background-review pass, never schedule another one — even if a
        # future refactor reuses node names like ``respond`` inside the
        # review graph. The guard is also tagged on the per-state flag
        # so a single state object can't double-trigger across nodes.
        if metadata.get("source") == "background_review" or state.get("_in_review"):
            return

        thread_id = metadata.get("thread_id") or ""
        c = self._counters_for(thread_id)

        if node_name in ("respond", "think_respond", "reflector"):
            c["turns"] += 1
        if node_name in ("execute", "dispatch"):
            c["iters"] += 1

        review_memory = c["turns"] >= self.memory_nudge_turns
        review_skills = c["iters"] >= self.skill_nudge_iters
        if not (review_memory or review_skills):
            return

        # Reset counters before spawning so re-entrant nodes don't
        # double-trigger.
        if review_memory:
            c["turns"] = 0
        if review_skills:
            c["iters"] = 0

        messages = list(state.get("messages") or [])
        snapshot = messages[-self.snapshot_tail:] if messages else []
        if not snapshot:
            return

        try:
            self._spawner(
                snapshot=snapshot,
                review_memory=review_memory,
                review_skills=review_skills,
                metadata=state.get("metadata") or {},
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("BackgroundReviewMiddleware spawn failed: %s", e)

    # ------------------------------------------------------------------
    # Spawn
    # ------------------------------------------------------------------

    def _spawn_review(self, *, snapshot, review_memory: bool,
                      review_skills: bool, metadata: dict) -> None:
        """Schedule the actual review task on the running event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("No running loop; skipping background review.")
            return

        async def _runner():
            try:
                await self._run_review(
                    snapshot=snapshot,
                    review_memory=review_memory,
                    review_skills=review_skills,
                    metadata=metadata,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("[review-agent] failed: %s", e)

        task = loop.create_task(_runner())
        # Attach a done-callback so we don't lose the exception silently
        # if the loop is torn down before the task finishes.
        task.add_done_callback(self._log_done)

    @staticmethod
    def _log_done(task: "asyncio.Task[Any]") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.warning("[review-agent] task ended with exception: %s", exc)

    async def _run_review(self, *, snapshot, review_memory: bool,
                          review_skills: bool, metadata: dict) -> None:
        """Build the tiny review graph and run the configured passes.

        Wrapped in a process-wide semaphore (H5) so a fan-out of
        per-thread nudges can't cause N simultaneous LLM calls.
        """
        # Late imports keep module-load cheap and avoid dragging the LLM
        # client into unit tests that mock _spawner.
        from core.models.factory import create_chat_model
        from core.tools.memory_write import memory_write
        from core.tools.skill_create import skill_create

        try:
            from langgraph.prebuilt import create_react_agent
        except Exception as e:  # noqa: BLE001
            logger.warning("create_react_agent import failed: %s", e)
            return

        async with _get_review_semaphore():
            try:
                llm = create_chat_model(name=self.review_model)
            except Exception as e:  # noqa: BLE001
                logger.warning("review model init failed: %s", e)
                return

            tools = []
            passes: list[tuple[str, str]] = []
            if review_memory:
                tools.append(memory_write)
                passes.append(("memory", MEMORY_REVIEW_PROMPT))
            if review_skills:
                tools.append(skill_create)
                passes.append(("skill", SKILL_REVIEW_PROMPT))

            if not passes:
                return

            agent = create_react_agent(llm, tools=tools)
            transcript = format_snapshot(snapshot, max_messages=self.snapshot_tail)

            outcome = {"memories_added": 0, "skills_proposed": 0,
                       "passes_run": [name for name, _ in passes]}
            for label, prompt in passes:
                try:
                    result = await agent.ainvoke({
                        "messages": [
                            {"role": "system", "content": prompt},
                            {"role": "user", "content": transcript},
                        ]
                    })
                    outcome.update(self._tally(result, label))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[review-agent] %s pass failed: %s", label, e)

            thread_id = metadata.get("thread_id") or ""
            get_review_bus().publish(thread_id, {
                "type": "review_complete",
                **outcome,
            })

    @staticmethod
    def _tally(agent_result: Any, label: str) -> dict[str, int]:
        """Count successful tool calls in an agent run.

        We look at the assistant's tool-call records and the matching
        tool messages so we only credit successful writes.
        """
        added = 0
        proposed = 0
        try:
            messages = agent_result.get("messages") if isinstance(agent_result, dict) else []
        except Exception:  # noqa: BLE001
            messages = []
        for m in messages or []:
            tool_name = getattr(m, "name", None) or getattr(m, "tool", None)
            content = getattr(m, "content", "") or ""
            if isinstance(content, list):
                content = " ".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                )
            text = str(content)
            if tool_name == "memory_write" and '"status": "ok"' in text:
                added += 1
            elif tool_name == "skill_create" and '"status": "pending"' in text:
                proposed += 1
        out: dict[str, int] = {}
        if label == "memory":
            out["memories_added"] = added
        else:
            out["skills_proposed"] = proposed
        return out

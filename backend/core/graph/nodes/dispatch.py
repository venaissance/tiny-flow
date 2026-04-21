# backend/core/graph/nodes/dispatch.py
"""Dispatch node — construct TaskSpec(s) for subagent execution.

The plan node emits `metadata.subtasks` as a list of DAG step dicts
(`{id, task, deps}`). Dispatch maps each step to a TaskSpec carrying the
step id + deps so execute can topologically sort them and inject prior
task outputs into downstream descriptions.

Backward compat: if subtasks is a list of plain strings (legacy shape
that may slip through from older callers), each string becomes an
independent task with no deps.
"""
from __future__ import annotations

from core.executor.task import TaskSpec
from core.graph.state import GraphState


def dispatch_node(state: GraphState) -> dict:
    """Build TaskSpec(s) from the plan node's subtasks list."""
    meta = state.get("metadata", {})
    subtasks = meta.get("subtasks") or []

    # Multi-step DAG path — covers both Ultra (all-independent) and Pro-with-deps.
    if subtasks and len(subtasks) > 1:
        tasks = [_task_from_step(s) for s in subtasks]
        return {"pending_tasks": tasks}

    # Single-task fallback: pull description from metadata or last user message.
    description = meta.get("task_description", "")
    if not description:
        for msg in reversed(state["messages"]):
            if hasattr(msg, "content") and isinstance(msg.content, str):
                description = msg.content
                break

    # If a single-step DAG was produced, still honor its step_id so downstream
    # logging and result keying stays consistent.
    step_id = None
    if subtasks and len(subtasks) == 1 and isinstance(subtasks[0], dict):
        step_id = subtasks[0].get("id")
        description = subtasks[0].get("task") or description

    task = TaskSpec(
        step_id=step_id,
        type="subagent",
        description=description,
        agent_type=meta.get("suggested_agent_type", "general"),
        tools=["web_search", "run_skill"],
    )
    return {"pending_tasks": [task]}


def _task_from_step(step) -> TaskSpec:
    """Convert a plan step into a TaskSpec. Accepts dict (DAG) or str (legacy)."""
    if isinstance(step, dict):
        return TaskSpec(
            step_id=step.get("id"),
            type="subagent",
            description=step.get("task", ""),
            deps=list(step.get("deps") or []),
            tools=["web_search", "run_skill"],
        )
    # Legacy: plain string → independent task, no step_id.
    return TaskSpec(
        type="subagent",
        description=str(step),
        tools=["web_search", "run_skill"],
    )

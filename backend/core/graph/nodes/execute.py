# backend/core/graph/nodes/execute.py
"""Execute node — runs one topological batch of ready tasks per invocation.

A task is "ready" when all of its `deps` are already present in
`completed_tasks` (keyed by step_id). Each ready task has its description
rendered: `{{step_id}}` placeholders are replaced with the corresponding
prior task's output before the subagent runs.

Batches with >1 ready task run in parallel via the shared ExecutorPool;
single-task batches run inline to keep Pro-mode per-TODO SSE cadence.
Tasks not ready in this cycle stay in `pending_tasks` for the next
graph iteration.
"""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import as_completed
from typing import Any

from core.executor.pool import get_executor_pool
from core.executor.runner import SubagentRunner
from core.executor.task import TaskResult, TaskSpec
from core.graph.state import GraphState

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def _render(task: TaskSpec, step_outputs: dict[str, str]) -> TaskSpec:
    """Substitute {{step_id}} placeholders in description with prior outputs.

    Returns a new TaskSpec; the original is left untouched so state-replay
    during graph loops remains deterministic.
    """
    if not step_outputs or "{{" not in task.description:
        return task

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        return step_outputs.get(key, match.group(0))

    rendered = _PLACEHOLDER_RE.sub(_sub, task.description)
    return TaskSpec(
        id=task.id,
        step_id=task.step_id,
        type=task.type,
        description=rendered,
        deps=list(task.deps),
        prior_results={k: step_outputs[k] for k in task.deps if k in step_outputs},
        agent_type=task.agent_type,
        skill_name=task.skill_name,
        skill_system_prompt=task.skill_system_prompt,
        tools=task.tools,
        timeout=task.timeout,
    )


def _run_single_task(task: TaskSpec, model: Any) -> tuple[TaskResult, list[dict]]:
    """Execute a single task. Returns (TaskResult, tool_call_log)."""
    start = time.time()

    if task.type == "skill_inject":
        return TaskResult(
            task_id=task.id, step_id=task.step_id,
            status="completed", output=task.description,
        ), []

    runner = SubagentRunner(
        model=model,
        system_prompt=task.skill_system_prompt or "",
        tool_names=task.tools,
    )
    sub_result = runner.run(task.description, task.id)

    tool_calls = [
        {
            "name": tc.get("name", ""),
            "query": tc.get("args", {}).get("query", ""),
            "preview": tc.get("result_preview", "")[:150],
        }
        for tc in runner.tool_call_log
    ]

    duration = time.time() - start
    return TaskResult(
        task_id=task.id,
        step_id=task.step_id,
        status=sub_result.status.value,
        output=sub_result.output,
        error=sub_result.error,
        skill_name=task.skill_name,
        duration_seconds=duration,
    ), tool_calls


def _ready_split(
    pending: list[TaskSpec], completed_step_ids: set[str]
) -> tuple[list[TaskSpec], list[TaskSpec]]:
    """Split pending tasks into (ready, not_ready) based on dep satisfaction."""
    ready: list[TaskSpec] = []
    not_ready: list[TaskSpec] = []
    for t in pending:
        if not t.deps or set(t.deps) <= completed_step_ids:
            ready.append(t)
        else:
            not_ready.append(t)
    return ready, not_ready


def execute_node(state: GraphState, model: Any) -> dict:
    """Execute one ready batch.

    - Pro mode (no deps, single task): one task → runs → next cycle sees empty pending.
    - Pro mode with DAG deps: each cycle runs the tasks whose deps are satisfied,
      leaving unmet ones for later cycles. Downstream descriptions receive
      upstream outputs via {{step_id}} substitution.
    - Ultra mode: planner guarantees all deps empty ⇒ first batch is everyone,
      same parallel fan-out as before.
    """
    tasks = state.get("pending_tasks", [])
    if not tasks:
        return {"pending_tasks": [], "iteration": state.get("iteration", 0) + 1}

    completed: list[TaskResult] = state.get("completed_tasks", [])
    step_outputs: dict[str, str] = {
        r.step_id: r.output
        for r in completed
        if r.step_id and r.status == "completed" and r.output
    }

    ready, not_ready = _ready_split(tasks, set(step_outputs.keys()))
    if not ready:
        logger.warning(
            "execute_node: %d pending tasks but none ready — possible unsatisfied deps",
            len(tasks),
        )
        return {
            "pending_tasks": [],
            "iteration": state.get("iteration", 0) + 1,
        }

    todos = list(state.get("todos", []))
    pending_todos = [t for t in todos if t.status == "pending"]

    # Render placeholders using prior outputs
    rendered = [_render(t, step_outputs) for t in ready]

    mode = state.get("execution_mode", "pro")
    all_results: list[TaskResult] = []
    all_tool_calls: list[dict] = []

    if len(rendered) > 1:
        # Parallel batch (covers Ultra and Pro-DAG multi-ready layers)
        for t in pending_todos[: len(rendered)]:
            t.status = "in_progress"

        pool = get_executor_pool()
        logger.info(
            "execute_node[%s]: running batch of %d ready task(s) in parallel",
            mode, len(rendered),
        )
        futures = {
            pool.submit_scheduled(
                _run_single_task, task.timeout or 300, task, model,
            ): (task, i)
            for i, task in enumerate(rendered)
        }
        for future in as_completed(futures):
            task, idx = futures[future]
            try:
                result, tool_calls = future.result()
                all_results.append(result)
                all_tool_calls.extend(tool_calls)
                if idx < len(pending_todos):
                    pending_todos[idx].status = (
                        "completed" if result.status == "completed" else "failed"
                    )
            except TimeoutError:
                logger.warning("Task %s timed out after %ss", task.id, task.timeout)
                all_results.append(TaskResult(
                    task_id=task.id, step_id=task.step_id,
                    status="timed_out", error=f"Timed out after {task.timeout}s",
                ))
                if idx < len(pending_todos):
                    pending_todos[idx].status = "failed"
            except Exception as e:
                logger.exception("Task %s failed: %s", task.id, e)
                all_results.append(TaskResult(
                    task_id=task.id, step_id=task.step_id,
                    status="failed", error=str(e),
                ))
                if idx < len(pending_todos):
                    pending_todos[idx].status = "failed"
    else:
        # Single-task batch (Pro per-TODO streaming preserved)
        task = rendered[0]
        if pending_todos:
            pending_todos[0].status = "in_progress"

        result, tool_calls = _run_single_task(task, model)
        all_results.append(result)
        all_tool_calls.extend(tool_calls)

        if pending_todos:
            pending_todos[0].status = (
                "completed" if result.status == "completed" else "failed"
            )

        # Single-task skill case: no further pending_tasks AND no DAG remainder
        # ⇒ mark all remaining TODOs completed. Preserves the legacy behavior
        # where a self-contained skill (e.g. pulse) satisfies every TODO in one shot.
        if not not_ready and result.status == "completed":
            for t in todos:
                if t.status == "pending":
                    t.status = "completed"

    return {
        "pending_tasks": not_ready,
        "completed_tasks": list(completed) + all_results,
        "iteration": state.get("iteration", 0) + 1,
        "last_tool_calls": all_tool_calls,
        "todos": todos,
    }

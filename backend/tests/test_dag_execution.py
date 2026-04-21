# backend/tests/test_dag_execution.py
"""DAG execution coverage for dispatch + execute.

Isolates the topological batching and {{step_id}} rendering behavior
added to execute_node. Uses skill_inject tasks where `description` is
the output, keeping the tests deterministic (no LLM mocks needed).
"""
from __future__ import annotations

import pytest

from core.executor.task import TaskSpec, TaskResult
from core.graph.nodes.dispatch import dispatch_node
from core.graph.nodes.execute import execute_node, _render, _ready_split
from tests.conftest import MockChatModel, make_state


# ---------------------------------------------------------------------------
# _render — {{step_id}} placeholder substitution
# ---------------------------------------------------------------------------


class TestRender:
    def test_substitutes_placeholder_with_prior_output(self):
        task = TaskSpec(
            type="skill_inject",
            step_id="s2",
            description="ppt based on {{s1}} content",
            deps=["s1"],
        )
        rendered = _render(task, {"s1": "AI trends: Claude 4.7 leads"})
        assert "AI trends: Claude 4.7 leads" in rendered.description
        assert "{{s1}}" not in rendered.description
        # Original untouched (state-replay determinism)
        assert "{{s1}}" in task.description

    def test_leaves_unresolved_placeholder_when_step_missing(self):
        task = TaskSpec(description="refers {{ghost}}", deps=["ghost"])
        rendered = _render(task, {"s1": "x"})
        assert rendered.description == "refers {{ghost}}"

    def test_noop_when_no_placeholder(self):
        task = TaskSpec(description="plain text")
        rendered = _render(task, {"s1": "ignored"})
        assert rendered is task  # fast-path: returns same instance

    def test_prior_results_populated_for_deps(self):
        task = TaskSpec(description="uses {{s1}} and {{s2}}", deps=["s1", "s2"])
        rendered = _render(task, {"s1": "A", "s2": "B", "s3": "C"})
        assert rendered.prior_results == {"s1": "A", "s2": "B"}
        assert "s3" not in rendered.prior_results

    def test_whitespace_tolerant_placeholder(self):
        task = TaskSpec(description="uses {{ s1 }}", deps=["s1"])
        rendered = _render(task, {"s1": "hello"})
        assert rendered.description == "uses hello"


# ---------------------------------------------------------------------------
# _ready_split
# ---------------------------------------------------------------------------


class TestReadySplit:
    def test_no_deps_always_ready(self):
        tasks = [TaskSpec(step_id="s1"), TaskSpec(step_id="s2")]
        ready, not_ready = _ready_split(tasks, set())
        assert len(ready) == 2
        assert not_ready == []

    def test_unmet_deps_stay_not_ready(self):
        tasks = [
            TaskSpec(step_id="s1", deps=[]),
            TaskSpec(step_id="s2", deps=["s1"]),
        ]
        ready, not_ready = _ready_split(tasks, set())
        assert [t.step_id for t in ready] == ["s1"]
        assert [t.step_id for t in not_ready] == ["s2"]

    def test_partial_completion_unblocks_next_layer(self):
        tasks = [
            TaskSpec(step_id="s2", deps=["s1"]),
            TaskSpec(step_id="s3", deps=["s1", "s2"]),
        ]
        ready, not_ready = _ready_split(tasks, {"s1"})
        assert [t.step_id for t in ready] == ["s2"]
        assert [t.step_id for t in not_ready] == ["s3"]


# ---------------------------------------------------------------------------
# dispatch_node → TaskSpec mapping
# ---------------------------------------------------------------------------


class TestDispatchDAGMapping:
    def test_dag_subtasks_become_task_specs_with_step_id_and_deps(self):
        state = make_state(
            "chain",
            execution_mode="pro",
            metadata={
                "subtasks": [
                    {"id": "s1", "task": "research", "deps": []},
                    {"id": "s2", "task": "write from {{s1}}", "deps": ["s1"]},
                ]
            },
        )
        result = dispatch_node(state)
        tasks = result["pending_tasks"]
        assert len(tasks) == 2
        assert tasks[0].step_id == "s1"
        assert tasks[0].deps == []
        assert tasks[1].step_id == "s2"
        assert tasks[1].deps == ["s1"]
        assert "{{s1}}" in tasks[1].description

    def test_single_dag_step_uses_step_id(self):
        state = make_state(
            "one",
            execution_mode="pro",
            metadata={"subtasks": [{"id": "s1", "task": "solo", "deps": []}]},
        )
        result = dispatch_node(state)
        assert len(result["pending_tasks"]) == 1
        assert result["pending_tasks"][0].step_id == "s1"
        assert result["pending_tasks"][0].description == "solo"

    def test_legacy_string_subtasks_still_dispatch(self):
        """Old callers that pass subtasks as a list of strings still work,
        just with no step_id/deps (independent tasks)."""
        state = make_state(
            "legacy",
            execution_mode="ultra",
            metadata={"subtasks": ["a", "b", "c"]},
        )
        result = dispatch_node(state)
        tasks = result["pending_tasks"]
        assert len(tasks) == 3
        assert all(t.step_id is None for t in tasks)
        assert all(t.deps == [] for t in tasks)

    def test_no_subtasks_uses_single_task_fallback(self):
        state = make_state(
            "fallback",
            execution_mode="pro",
            metadata={"task_description": "just do this"},
        )
        result = dispatch_node(state)
        assert len(result["pending_tasks"]) == 1
        assert result["pending_tasks"][0].description == "just do this"


# ---------------------------------------------------------------------------
# execute_node — DAG shapes end-to-end
# ---------------------------------------------------------------------------


class TestExecuteDAGShapes:
    """Uses skill_inject tasks so output == description, no LLM needed.

    The graph loop would call execute_node multiple times; these tests call
    it once per layer and thread the state manually to verify scheduling.
    """

    def _step(self, step_id: str, body: str, deps: list[str] | None = None) -> TaskSpec:
        return TaskSpec(
            type="skill_inject",
            step_id=step_id,
            description=body,
            deps=deps or [],
        )

    def test_linear_chain_flows_output_downstream(self):
        """s1 → s2 → s3: cycle N runs s_N with upstream output injected."""
        tasks = [
            self._step("s1", "research result X"),
            self._step("s2", "based on {{s1}}", deps=["s1"]),
            self._step("s3", "final using {{s2}}", deps=["s2"]),
        ]
        state = make_state(execution_mode="pro", pending_tasks=tasks)

        # Cycle 1: only s1 ready
        r1 = execute_node(state, MockChatModel())
        assert len(r1["completed_tasks"]) == 1
        assert r1["completed_tasks"][0].step_id == "s1"
        assert r1["completed_tasks"][0].output == "research result X"
        assert len(r1["pending_tasks"]) == 2

        # Cycle 2: s2 ready, rendered with s1's output
        state["pending_tasks"] = r1["pending_tasks"]
        state["completed_tasks"] = r1["completed_tasks"]
        r2 = execute_node(state, MockChatModel())
        # Find the fresh result for s2
        s2_result = next(r for r in r2["completed_tasks"] if r.step_id == "s2")
        assert s2_result.output == "based on research result X"

        # Cycle 3: s3 ready, rendered with s2's output
        state["pending_tasks"] = r2["pending_tasks"]
        state["completed_tasks"] = r2["completed_tasks"]
        r3 = execute_node(state, MockChatModel())
        s3_result = next(r for r in r3["completed_tasks"] if r.step_id == "s3")
        assert s3_result.output == "final using based on research result X"
        assert r3["pending_tasks"] == []

    def test_fanout_single_cycle_parallel(self):
        """All-independent DAG → everyone is ready in cycle 1."""
        tasks = [
            self._step("s1", "A"),
            self._step("s2", "B"),
            self._step("s3", "C"),
        ]
        state = make_state(execution_mode="ultra", pending_tasks=tasks)

        r = execute_node(state, MockChatModel())
        assert len(r["completed_tasks"]) == 3
        assert r["pending_tasks"] == []
        got = {res.step_id: res.output for res in r["completed_tasks"]}
        assert got == {"s1": "A", "s2": "B", "s3": "C"}

    def test_diamond_shape_merges_two_upstreams(self):
        """s1 → {s2, s3} → s4. Cycle 1: s1. Cycle 2: s2+s3 parallel. Cycle 3: s4 sees both."""
        tasks = [
            self._step("s1", "seed"),
            self._step("s2", "left={{s1}}", deps=["s1"]),
            self._step("s3", "right={{s1}}", deps=["s1"]),
            self._step("s4", "merge {{s2}} and {{s3}}", deps=["s2", "s3"]),
        ]
        state = make_state(execution_mode="pro", pending_tasks=tasks)

        r1 = execute_node(state, MockChatModel())
        assert {r.step_id for r in r1["completed_tasks"]} == {"s1"}

        state["pending_tasks"] = r1["pending_tasks"]
        state["completed_tasks"] = r1["completed_tasks"]
        r2 = execute_node(state, MockChatModel())
        new_r2 = [r for r in r2["completed_tasks"] if r.step_id in ("s2", "s3")]
        assert {r.step_id for r in new_r2} == {"s2", "s3"}
        assert {r.output for r in new_r2} == {"left=seed", "right=seed"}

        state["pending_tasks"] = r2["pending_tasks"]
        state["completed_tasks"] = r2["completed_tasks"]
        r3 = execute_node(state, MockChatModel())
        s4 = next(r for r in r3["completed_tasks"] if r.step_id == "s4")
        assert "left=seed" in s4.output and "right=seed" in s4.output

    def test_deadlock_returns_empty_pending_with_warning(self, caplog):
        """If no task is ready (deps never completable), execute drains and logs."""
        tasks = [self._step("s2", "orphan", deps=["never_exists"])]
        state = make_state(execution_mode="pro", pending_tasks=tasks)

        with caplog.at_level("WARNING"):
            r = execute_node(state, MockChatModel())
        assert r["pending_tasks"] == []
        assert any("none ready" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# Integration: plan → dispatch → execute (DAG path)
# ---------------------------------------------------------------------------


class TestPlanDispatchExecuteIntegration:
    def test_plan_dag_dispatched_and_rendered_through_execute(self):
        """LLM emits DAG → plan stores subtasks → dispatch builds TaskSpecs →
        execute threads outputs downstream."""
        from core.graph.nodes.plan import plan_node

        llm = MockChatModel([
            '{"steps":['
            '{"id":"s1","task":"[seed]","deps":[]},'
            '{"id":"s2","task":"derived from {{s1}}","deps":["s1"]}]}'
        ])
        state = make_state("chain me", execution_mode="pro")

        plan_result = plan_node(state, llm)
        # Merge plan outputs into state (graph does this via reducers)
        state["todos"] = plan_result["todos"]
        state["metadata"] = plan_result["metadata"]

        disp = dispatch_node(state)
        state["pending_tasks"] = disp["pending_tasks"]

        # Convert subagent tasks to skill_inject for deterministic output
        for t in state["pending_tasks"]:
            t.type = "skill_inject"

        # Cycle 1: s1 only
        r1 = execute_node(state, MockChatModel())
        state["pending_tasks"] = r1["pending_tasks"]
        state["completed_tasks"] = r1["completed_tasks"]
        assert {r.step_id for r in r1["completed_tasks"]} == {"s1"}

        # Cycle 2: s2 rendered with s1
        r2 = execute_node(state, MockChatModel())
        s2 = next(r for r in r2["completed_tasks"] if r.step_id == "s2")
        assert s2.output == "derived from [seed]"

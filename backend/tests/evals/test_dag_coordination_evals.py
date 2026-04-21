# backend/tests/evals/test_dag_coordination_evals.py
"""Behavior evals for multi-subagent DAG coordination.

These evals ask: "when a user says 'research then make a PPT', does the
downstream task actually see the research result?" — NOT "was the
middleware called?".

The unit tests in tests/test_dag_execution.py assert the mechanism
(placeholder substitution works). These evals assert the end-user visible
behavior: that plan → dispatch → execute threads information from an
upstream task to its downstream consumer.
"""
from __future__ import annotations

import time
from typing import Any

import pytest

from core.executor.task import TaskSpec
from core.graph.nodes.dispatch import dispatch_node
from core.graph.nodes.execute import execute_node
from core.graph.nodes.plan import plan_node
from tests.conftest import MockChatModel, make_state


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_dag_to_completion(
    plan_json: str,
    *,
    execution_mode: str = "pro",
    max_cycles: int = 10,
) -> dict:
    """Drive plan → dispatch → execute loop until pending_tasks is empty.

    Converts subagent tasks to skill_inject so `output == description`
    (deterministic — no real LLM needed to test threading).
    """
    llm = MockChatModel([plan_json])
    state = make_state("user request", execution_mode=execution_mode)

    plan_out = plan_node(state, llm)
    state["todos"] = plan_out.get("todos", [])
    state["metadata"] = plan_out.get("metadata", state.get("metadata", {}))
    if "execution_mode" in plan_out:
        state["execution_mode"] = plan_out["execution_mode"]

    disp = dispatch_node(state)
    state["pending_tasks"] = disp["pending_tasks"]
    for t in state["pending_tasks"]:
        t.type = "skill_inject"

    cycles = 0
    while state.get("pending_tasks") and cycles < max_cycles:
        r = execute_node(state, MockChatModel())
        state["pending_tasks"] = r["pending_tasks"]
        state["completed_tasks"] = r["completed_tasks"]
        cycles += 1

    return {"state": state, "cycles": cycles}


# ---------------------------------------------------------------------------
# Correctness evals
# ---------------------------------------------------------------------------


@pytest.mark.eval_category("dag_coordination")
@pytest.mark.correctness
def test_eval_research_then_ppt_sees_research_output():
    """[dag_coordination] The PPT subagent receives the research output.

    Why this matters: the most common real-world multi-step user ask is
    "调研 X 然后基于调研做 Y". A DAG without prior-result injection would
    sequence the tasks but the Y task wouldn't know what X produced —
    the slides would be generic and disconnected from the research.

    User-facing failure this catches:
    User: "调研 AI 最新趋势，然后做 PPT"
    Bad: PPT contains generic AI content (skill's prior knowledge, not research)
    Good: PPT content derives from the actual research task output
    """
    plan = (
        '{"steps":['
        '{"id":"s1","task":"AI 研究报告：Claude Opus 4.7 和 Gemini 3 领先","deps":[]},'
        '{"id":"s2","task":"基于 {{s1}} 制作演示文稿","deps":["s1"]}]}'
    )
    result = _run_dag_to_completion(plan)
    completed = result["state"]["completed_tasks"]
    ppt_task = next(r for r in completed if r.step_id == "s2")

    # The PPT task's output must contain the research content, not the raw placeholder.
    assert "{{s1}}" not in ppt_task.output, (
        "PPT task description was never rendered — {{s1}} placeholder leaked through"
    )
    assert "Claude Opus 4.7" in ppt_task.output, (
        f"PPT task did not receive research content. Got: {ppt_task.output!r}"
    )


@pytest.mark.eval_category("dag_coordination")
@pytest.mark.correctness
def test_eval_diamond_dag_merges_both_upstreams():
    """[dag_coordination] A task with two deps sees both upstream outputs.

    Scenario: 'compare React vs Vue, then recommend'.
    The comparison task (s3) has deps=[s1, s2] and must receive both
    research outputs before making its recommendation — otherwise it
    hallucinates half the comparison.
    """
    plan = (
        '{"steps":['
        '{"id":"s1","task":"React: 函数组件 + Hooks","deps":[]},'
        '{"id":"s2","task":"Vue: Composition API + Reactive","deps":[]},'
        '{"id":"s3","task":"对比两者: {{s1}} vs {{s2}}","deps":["s1","s2"]}]}'
    )
    result = _run_dag_to_completion(plan)
    completed = result["state"]["completed_tasks"]
    compare = next(r for r in completed if r.step_id == "s3")

    assert "React: 函数组件 + Hooks" in compare.output
    assert "Vue: Composition API + Reactive" in compare.output
    assert "{{s" not in compare.output, "Placeholder leaked: deps not all rendered"


@pytest.mark.eval_category("dag_coordination")
@pytest.mark.correctness
def test_eval_independent_fanout_all_complete():
    """[dag_coordination] All-independent DAG runs every task and completes in 1 cycle."""
    plan = (
        '{"steps":['
        '{"id":"s1","task":"搜索 A","deps":[]},'
        '{"id":"s2","task":"搜索 B","deps":[]},'
        '{"id":"s3","task":"搜索 C","deps":[]}]}'
    )
    result = _run_dag_to_completion(plan)
    completed = result["state"]["completed_tasks"]
    assert len(completed) == 3
    assert result["cycles"] == 1
    assert {r.step_id for r in completed} == {"s1", "s2", "s3"}


@pytest.mark.eval_category("dag_coordination")
@pytest.mark.correctness
def test_eval_linear_chain_sequential_with_injection():
    """[dag_coordination] Linear chain: each step sees the immediately
    prior step's output, and completes in exactly N cycles for N steps."""
    plan = (
        '{"steps":['
        '{"id":"s1","task":"A","deps":[]},'
        '{"id":"s2","task":"B=[{{s1}}]","deps":["s1"]},'
        '{"id":"s3","task":"C=[{{s2}}]","deps":["s2"]}]}'
    )
    result = _run_dag_to_completion(plan)
    completed = result["state"]["completed_tasks"]
    assert result["cycles"] == 3

    by_id = {r.step_id: r.output for r in completed}
    assert by_id["s1"] == "A"
    assert by_id["s2"] == "B=[A]"
    assert by_id["s3"] == "C=[B=[A]]"


@pytest.mark.eval_category("dag_coordination")
@pytest.mark.correctness
def test_eval_legacy_parallel_format_still_works():
    """[dag_coordination] Back-compat: the legacy {steps:[str], parallel:true}
    shape is lifted to an all-independent DAG and still executes correctly.

    Protects callers emitting the old format from silently breaking."""
    plan = '{"steps":["task A","task B"],"parallel":true}'
    result = _run_dag_to_completion(plan, execution_mode="pro")
    completed = result["state"]["completed_tasks"]
    assert len(completed) == 2
    outputs = {r.output for r in completed}
    assert outputs == {"task A", "task B"}


# ---------------------------------------------------------------------------
# Efficiency evals
# ---------------------------------------------------------------------------


@pytest.mark.eval_category("efficiency")
@pytest.mark.efficiency
def test_eval_dag_cycle_count_matches_depth():
    """[efficiency] A DAG of depth D completes in exactly D cycles.

    Protects against accidental serialization of parallel layers
    (e.g. if a future refactor makes execute run one task per cycle
    always, a 2-wide layer would take 2 cycles instead of 1).
    """
    # Diamond: depth 3 (s1 → {s2,s3} → s4) → 3 cycles
    plan = (
        '{"steps":['
        '{"id":"s1","task":"root","deps":[]},'
        '{"id":"s2","task":"L={{s1}}","deps":["s1"]},'
        '{"id":"s3","task":"R={{s1}}","deps":["s1"]},'
        '{"id":"s4","task":"merge {{s2}} {{s3}}","deps":["s2","s3"]}]}'
    )
    result = _run_dag_to_completion(plan)
    assert result["cycles"] == 3, (
        f"Diamond DAG (depth 3) took {result['cycles']} cycles, "
        f"expected 3. Parallel layer may have serialized."
    )


@pytest.mark.eval_category("efficiency")
@pytest.mark.efficiency
def test_eval_dag_scheduling_latency():
    """[efficiency] Plan→dispatch→execute scheduling for a 4-node DAG
    completes in < 1 second (with skill_inject, no LLM)."""
    plan = (
        '{"steps":['
        '{"id":"s1","task":"a","deps":[]},'
        '{"id":"s2","task":"b={{s1}}","deps":["s1"]},'
        '{"id":"s3","task":"c={{s1}}","deps":["s1"]},'
        '{"id":"s4","task":"d={{s2}}{{s3}}","deps":["s2","s3"]}]}'
    )
    t0 = time.perf_counter()
    _run_dag_to_completion(plan)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 1000, f"DAG scheduling took {elapsed_ms:.1f}ms (budget 1000ms)"

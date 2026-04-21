# backend/core/graph/nodes/plan.py
"""Plan node — decompose task into a DAG of sub-steps.

Each step carries an id, a natural-language task, and a deps list pointing
to earlier step ids. Execution mode is derived from the DAG shape (all
independent ⇒ parallelizable) rather than a separate boolean.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from core.executor.task import TodoItem
from core.graph.state import GraphState

logger = logging.getLogger(__name__)

PLAN_SYSTEM_PROMPT = (
    "分析用户请求，将其分解为 2-3 个子任务（最多 3 个），并标注任务间的依赖关系。\n\n"
    "你有以下能力：\n"
    "- web_search: 搜索互联网获取最新信息\n"
    "- run_skill(pulse): 生成科技日报\n"
    "- run_skill(frontend-slides): 制作 HTML 演示文稿/PPT\n\n"
    "在子任务描述中明确指出应使用哪个工具。\n"
    "若任务 B 需要任务 A 的产出，在 B 的 task 字段中用 {{s1}} 占位符引用 A 的输出，"
    "并在 B 的 deps 字段中列出 A 的 id。\n\n"
    "输出 JSON（严格格式）:\n"
    '{"steps": [{"id": "s1", "task": "...", "deps": []}, ...]}\n\n'
    "规则：\n"
    "- 每个 step 必须有唯一 id（推荐 s1/s2/s3）\n"
    "- deps 中的 id 必须在之前已定义\n"
    "- 完全独立的任务 deps 置空数组 []\n"
    "- 禁止循环依赖\n\n"
    "例如：\n"
    '- "研究 AI 和 NLP 最新趋势" → '
    '{"steps": ['
    '{"id":"s1","task":"用 web_search 研究 AI 最新趋势","deps":[]},'
    '{"id":"s2","task":"用 web_search 研究 NLP 最新趋势","deps":[]}]}\n'
    '- "先调研再做 PPT" → '
    '{"steps": ['
    '{"id":"s1","task":"用 web_search 调研相关内容","deps":[]},'
    '{"id":"s2","task":"用 run_skill(frontend-slides) 基于 {{s1}} 制作演示文稿","deps":["s1"]}]}\n'
    '- "生成 Pulse 日报" → '
    '{"steps": [{"id":"s1","task":"用 run_skill(pulse) 生成科技日报","deps":[]}]}\n\n'
    "只输出 JSON。"
)


def plan_node(state: GraphState, model: Any) -> dict:
    """Decompose task into TODO steps. Auto-upgrade to Ultra if all steps are independent."""
    user_query = _extract_user_query(state)
    mode = state.get("execution_mode", "pro")

    try:
        response = model.invoke([
            SystemMessage(content=PLAN_SYSTEM_PROMPT),
            HumanMessage(content=user_query),
        ])
        steps = _parse_plan(response.content)
    except Exception as e:
        logger.warning("Plan node failed: %s", e)
        steps = [{"id": "s1", "task": user_query, "deps": []}]

    todos = [TodoItem(content=s["task"]) for s in steps]
    result: dict = {"todos": todos}

    has_deps = any(s["deps"] for s in steps)
    all_independent = len(steps) > 1 and not has_deps

    # Auto-upgrade: if all steps are independent and we're in Pro, upgrade to Ultra
    if all_independent and mode == "pro":
        logger.info(f"Plan: {len(steps)} independent steps detected, upgrading pro → ultra")
        result["execution_mode"] = "ultra"
        result["metadata"] = {**state.get("metadata", {}), "subtasks": steps}
    elif mode == "ultra" or has_deps:
        # Ultra mode or any DAG with deps → expose subtasks to dispatch
        result["metadata"] = {**state.get("metadata", {}), "subtasks": steps}

    return result


def _extract_user_query(state: GraphState) -> str:
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, HumanMessage):
            return msg.content if isinstance(msg.content, str) else str(msg.content)
    return ""


def _parse_plan(text: str) -> list[dict]:
    """Parse DAG steps from LLM output.

    Returns a list of {"id", "task", "deps"} dicts. Accepts both the new DAG
    format and the legacy {"steps": [str], "parallel": bool} shape for
    backward compatibility — the latter is lifted into a DAG where parallel=true
    means all-independent and parallel=false means a linear chain.
    """
    # Strip <think>...</think> blocks (MiniMax M2.7)
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text).strip()
    # Strip markdown code fences
    cleaned = re.sub(r"```(?:json)?\s*", "", cleaned).strip().rstrip("`")
    # Extract outermost JSON object (handles nested braces unlike the old regex)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start:end + 1]
    data = json.loads(cleaned)

    raw_steps = data.get("steps", [])
    if not raw_steps or not isinstance(raw_steps, list):
        raise ValueError("Empty or invalid steps list")

    # Legacy format: list of strings + `parallel` flag → lift to DAG
    if all(isinstance(s, str) for s in raw_steps):
        parallel = bool(data.get("parallel", False))
        steps: list[dict] = []
        for i, task in enumerate(raw_steps):
            step_id = f"s{i + 1}"
            deps: list[str] = [] if parallel else ([f"s{i}"] if i > 0 else [])
            steps.append({"id": step_id, "task": str(task), "deps": deps})
        return _validate_dag(steps)

    # New DAG format
    steps = []
    for i, s in enumerate(raw_steps):
        if not isinstance(s, dict):
            raise ValueError(f"Step {i} must be an object")
        step_id = str(s.get("id") or f"s{i + 1}")
        task = str(s.get("task") or s.get("description") or "")
        deps_raw = s.get("deps") or []
        if not isinstance(deps_raw, list):
            raise ValueError(f"Step {step_id} deps must be a list")
        deps = [str(d) for d in deps_raw]
        if not task:
            raise ValueError(f"Step {step_id} missing task")
        steps.append({"id": step_id, "task": task, "deps": deps})
    return _validate_dag(steps)


def _validate_dag(steps: list[dict]) -> list[dict]:
    """Ensure unique ids, deps reference defined ids, and no cycles."""
    ids = [s["id"] for s in steps]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate step ids")
    id_set = set(ids)
    for s in steps:
        for d in s["deps"]:
            if d not in id_set:
                raise ValueError(f"Step {s['id']} depends on unknown id {d}")

    # Cycle detection via DFS (white=0/grey=1/black=2)
    color: dict[str, int] = {sid: 0 for sid in ids}
    adj = {s["id"]: s["deps"] for s in steps}

    def dfs(node: str) -> None:
        if color[node] == 2:
            return
        if color[node] == 1:
            raise ValueError(f"Cycle detected at {node}")
        color[node] = 1
        for nxt in adj[node]:
            dfs(nxt)
        color[node] = 2

    for sid in ids:
        dfs(sid)

    return steps

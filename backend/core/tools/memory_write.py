"""LangChain tool: write a single fact into the memory store.

Used by the background-review agent (and any other tool-using agent that
should persist a deliberate observation). Bypasses LLM-driven extraction:
the caller supplies the prose and the perspective directly. Merge logic
still runs to keep duplicates/contradictions tidy.
"""
from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

logger = logging.getLogger(__name__)


@tool("memory_write", parse_docstring=True)
def memory_write(perspective: str, content: str, category: str = "") -> str:
    """Persist a single durable fact into the agent's memory store.

    Use this only for facts worth remembering across sessions: tool
    behaviours, project conventions, user preferences, communication
    style, etc. Do not use for transient debugging info.

    Args:
        perspective: Either "env" (agent's view of tools/project) or
            "user" (the human's profile/preferences).
        content: Concise factual statement. One idea per call.
        category: Optional category label, e.g. "user_style",
            "env_tool". Free-form, used for grouping in the system
            prompt.
    """
    perspective = (perspective or "").strip().lower()
    if perspective not in ("env", "user"):
        return json.dumps({
            "status": "rejected",
            "error": f"perspective must be 'env' or 'user', got {perspective!r}",
        }, ensure_ascii=False)
    if not content or not content.strip():
        return json.dumps({
            "status": "rejected",
            "error": "content must not be empty",
        }, ensure_ascii=False)

    # Late import to avoid a hard dependency at module load time (the tool
    # is collected by langchain even when the engine isn't initialised).
    from core.memory.engine import get_memory_engine

    try:
        engine = get_memory_engine()
        fact = engine.write_fact(
            perspective=perspective,
            content=content.strip(),
            category=category.strip() or None,
            source_thread="background_review",
            confidence=0.7,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("memory_write failed: %s", e)
        return json.dumps({"status": "failed", "error": str(e)}, ensure_ascii=False)

    preview = fact.content[:60] + ("..." if len(fact.content) > 60 else "")
    return json.dumps({
        "status": "ok",
        "perspective": fact.perspective,
        "category": fact.category,
        "preview": preview,
    }, ensure_ascii=False)

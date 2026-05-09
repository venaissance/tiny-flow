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

# Reuse the exact same dangerous-pattern table as skill_create so a
# poisoned transcript can't write its payload to memory and have the
# next session's system prompt happily inject it. C2 hardening.
from core.tools.skill_create import DANGEROUS_PATTERNS, _scan_dangerous

logger = logging.getLogger(__name__)


# A memory fact is a short prose statement. Anything significantly longer
# is either junk (whole conversation transcripts being dumped in) or a
# prompt-injection attempt — refuse early.
_MAX_CONTENT_CHARS = 500


@tool("memory_write", parse_docstring=True)
def memory_write(perspective: str, content: str, category: str = "") -> str:
    """Persist a single durable fact into the agent's memory store.

    Use this only for facts worth remembering across sessions: tool
    behaviours, project conventions, user preferences, communication
    style, etc. Do not use for transient debugging info. Content must be
    a short prose statement (<= 500 chars) free of shell snippets or
    obvious injection patterns.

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
    content = content.strip()

    # Length cap — long "memories" are almost always junk transcripts
    # being dumped through the tool, and they bloat the system prompt
    # at the same time as expanding the injection surface.
    if len(content) > _MAX_CONTENT_CHARS:
        return json.dumps({
            "status": "rejected",
            "error": f"content too long ({len(content)} > {_MAX_CONTENT_CHARS} chars)",
        }, ensure_ascii=False)

    # Apply the same security scan as skill_create. The set of patterns
    # is intentionally shared (DANGEROUS_PATTERNS) so we can't drift —
    # adding a new pattern in one place protects both surfaces.
    danger = _scan_dangerous(content) or _scan_dangerous(category or "")
    if danger:
        logger.warning("memory_write refused %s/%s due to %s",
                       perspective, category or "-", danger)
        return json.dumps({
            "status": "refused",
            "error": f"security: pattern '{danger}' is not allowed in memory facts",
        }, ensure_ascii=False)

    # Late import to avoid a hard dependency at module load time (the tool
    # is collected by langchain even when the engine isn't initialised).
    from core.memory.engine import get_memory_engine

    try:
        engine = get_memory_engine()
        fact = engine.write_fact(
            perspective=perspective,
            content=content,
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


# Re-export so callers can introspect the shared pattern set without
# importing skill_create directly.
__all__ = ["memory_write", "DANGEROUS_PATTERNS"]

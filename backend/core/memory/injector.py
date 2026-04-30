"""Inject memory facts into system prompt with token budget.

Self-evolution v1: facts now have two perspectives (env / user) and are
rendered as two independent markdown blocks with their own token budgets.
This keeps "what the agent learned about its environment" from crowding
out "what the agent learned about the user" (and vice versa).
"""
from __future__ import annotations

from datetime import datetime

import tiktoken

from .storage import Fact

_encoder = tiktoken.get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    return len(_encoder.encode(text))


def _sort_facts(facts: list[Fact], min_confidence: float) -> list[Fact]:
    now = datetime.now()
    eligible = [f for f in facts if f.confidence >= min_confidence and f.replaced_by is None]

    def sort_key(f: Fact) -> float:
        try:
            last = datetime.fromisoformat(f.last_verified)
            days = max((now - last).days, 0)
        except (ValueError, TypeError):
            days = 0
        recency = 1.0 / (1 + days / 30)
        return f.confidence * recency

    eligible.sort(key=sort_key, reverse=True)
    return eligible


def _render_block(facts: list[Fact], token_budget: int, min_confidence: float) -> str:
    eligible = _sort_facts(facts, min_confidence)
    selected: dict[str, list[str]] = {}
    total_tokens = 0
    for f in eligible:
        line = f"- {f.content}"
        line_tokens = count_tokens(line)
        if total_tokens + line_tokens > token_budget:
            break
        cat = f.category
        selected.setdefault(cat, []).append(line)
        total_tokens += line_tokens
        f.access_count += 1

    if not selected:
        return ""

    parts = []
    for cat, lines in selected.items():
        parts.append(f"### {cat.title()}\n" + "\n".join(lines))
    return "\n\n".join(parts)


def build_memory_prompt(
    facts: list[Fact],
    token_budget: int = 500,
    min_confidence: float = 0.7,
    *,
    env_budget: int | None = None,
    user_budget: int | None = None,
) -> str:
    """Build the memory section of the system prompt.

    When facts carry a ``perspective`` field, we render two clearly
    labelled blocks ("Environment Memory" and "User Profile") with their
    own budgets (defaults: 300 + 200, capped by ``token_budget``).
    Untagged facts (legacy callers) fall back to the original single-block
    layout so existing tests keep their shape.
    """
    has_perspective = any(getattr(f, "perspective", None) in ("env", "user") for f in facts)
    if not has_perspective:
        return _render_block(facts, token_budget, min_confidence)

    if env_budget is None and user_budget is None:
        # Default split: 60% env / 40% user, but never exceed token_budget.
        env_budget = min(300, int(token_budget * 0.6))
        user_budget = min(200, token_budget - env_budget)
    else:
        env_budget = env_budget if env_budget is not None else 300
        user_budget = user_budget if user_budget is not None else 200

    env_facts = [f for f in facts if getattr(f, "perspective", "env") == "env"]
    user_facts = [f for f in facts if getattr(f, "perspective", None) == "user"]

    blocks: list[str] = []
    env_body = _render_block(env_facts, env_budget, min_confidence)
    if env_body:
        blocks.append("## Environment Memory\n" + env_body)
    user_body = _render_block(user_facts, user_budget, min_confidence)
    if user_body:
        blocks.append("## User Profile\n" + user_body)
    return "\n\n".join(blocks)

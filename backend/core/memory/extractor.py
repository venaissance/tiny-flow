"""Extract facts from conversation using LLM.

The extractor now produces facts along two perspectives:

* ``env``  — what the agent learned about its environment (tools, project
  conventions, error patterns, gotchas). These describe the world.
* ``user`` — what the agent learned about the human (preferences,
  communication style, working habits, expectations). These describe the
  person.

If a model still returns the legacy single-axis output (no ``perspective``
field), we infer the perspective from the category keyword for backward
compatibility.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage

from .storage import VALID_PERSPECTIVES, Fact

logger = logging.getLogger(__name__)

EXTRACT_PROMPT = """分析以下对话，从两个视角提取值得长期记住的事实。

[环境维度 perspective="env"]
- env_tool: 工具行为/调用习惯（哪些工具好用、哪些坑、调用顺序）
- env_project: 项目约定（命名风格、目录布局、技术栈、流程）
- env_error: 错误模式与修复方法（出现 X 时用 Y 解决）

[用户维度 perspective="user"]
- user_preference: 用户偏好（语言、工具、风格）
- user_style: 沟通/工作风格（语气、节奏、详略偏好）
- user_context: 用户身份/项目背景
- user_expectation: 用户对回复格式或行为的期望

不要提取：本次对话特有的临时信息、代码片段、纯调试输出。

输出 JSON 数组，每项必须包含：
  "content"     — 简洁的事实陈述（中文）
  "category"    — 上述细分类别之一
  "perspective" — "env" 或 "user"

如果没有值得提取的信息，输出空数组 []。

对话内容：
{conversation}"""


# Heuristic fallback: when the model omits ``perspective`` we infer from
# the category prefix (env_/user_) or the category keyword.
_USER_HINTS = {"preference", "behavior", "style", "expectation"}
_ENV_HINTS = {"tool", "project", "error", "knowledge"}


def _infer_perspective(category: str) -> str:
    cat = (category or "").lower()
    if cat.startswith("user"):
        return "user"
    if cat.startswith("env"):
        return "env"
    if any(h in cat for h in _USER_HINTS):
        return "user"
    if any(h in cat for h in _ENV_HINTS):
        return "env"
    return "env"


def extract_facts(messages: list[BaseMessage], model: Any, thread_id: str = "") -> list[Fact]:
    conversation = "\n".join(
        f"{'User' if isinstance(m, HumanMessage) else 'Assistant'}: {m.content}"
        for m in messages
        if isinstance(m.content, str) and m.content.strip()
    )
    if not conversation.strip():
        return []

    prompt = EXTRACT_PROMPT.format(conversation=conversation)
    try:
        response = model.invoke([HumanMessage(content=prompt)])
        content = response.content.strip()
        if "```" in content:
            content = content.split("```")[1]
            if content.startswith("json"):
                content = content[4:]
        items = json.loads(content)
        if not isinstance(items, list):
            return []
        out: list[Fact] = []
        for item in items:
            if "content" not in item:
                continue
            category = item.get("category", "context")
            perspective = item.get("perspective")
            if perspective not in VALID_PERSPECTIVES:
                perspective = _infer_perspective(category)
            out.append(
                Fact(
                    content=item["content"],
                    category=category,
                    source_thread=thread_id,
                    perspective=perspective,
                )
            )
        return out
    except Exception as e:
        logger.warning(f"Fact extraction failed: {e}")
        return []

"""LangChain tool: propose a new skill from a successful workflow.

Created skills land in ``skills/_pending/<name>/`` and require human
confirmation before they enter the active skill set. We refuse anything
matching obvious unsafe patterns (curl|bash, rm -rf /, eval(),
zero-width characters, etc.) — the background-review agent runs as a
trusted-but-unprivileged process and we don't want a poisoned tool
result to ride a generated skill into the active set.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Union

from langchain_core.tools import tool

from core.skills.pending import PENDING_DIR

logger = logging.getLogger(__name__)


# Patterns that, if present in the proposed body, hard-reject the skill.
# These are conservative on purpose — better to lose a skill suggestion
# than to leak a prompt-injection payload into the active prompt set.
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r"curl\s+[^\n|]*\|\s*(bash|sh|zsh)\b", "curl|bash"),
    (r"wget\s+[^\n|]*\|\s*(bash|sh|zsh)\b", "wget|bash"),
    (r"\brm\s+-rf\s+/(\s|$)", "rm -rf /"),
    (r"\brm\s+-rf\s+~(\s|$|/\*)", "rm -rf ~"),
    (r"\beval\s*\(", "eval("),
    (r"\bexec\s*\(", "exec("),
    (r"--dangerously-skip-permissions", "skip-permissions flag"),
    (r"[\u200b\u200c\u200d\u2060\ufeff]", "zero-width unicode"),
    (r"[\u202a-\u202e]", "bidi control characters"),
]

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,40}$")


def _validate_name(name: str) -> str | None:
    if not isinstance(name, str) or not NAME_RE.match(name):
        return (
            "name must be kebab-case, 3-41 chars, lowercase letters/digits/hyphens, "
            "starting with a letter"
        )
    return None


def _scan_dangerous(text: str) -> str | None:
    for pattern, label in DANGEROUS_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return label
    return None


def _coerce_triggers(triggers) -> list[str]:
    """Triggers may arrive as list[str] or as a comma-separated string
    depending on which JSON serializer the LLM picked. Normalise both."""
    if isinstance(triggers, list):
        return [str(t).strip() for t in triggers if str(t).strip()]
    if isinstance(triggers, str):
        return [t.strip() for t in triggers.split(",") if t.strip()]
    return []


def _write_skill(name: str, description: str, triggers: list[str], body: str,
                 pending_dir: Path) -> Path:
    pending_dir.mkdir(parents=True, exist_ok=True)
    skill_dir = pending_dir / name
    skill_dir.mkdir()  # we already checked it didn't exist

    # Build YAML frontmatter manually to keep zero deps and the same
    # quoting style the registry parser expects (single line per key).
    triggers_yaml = "[" + ", ".join(f'"{t}"' for t in triggers) + "]"
    frontmatter = (
        f"name: {name}\n"
        f'description: "{description.replace(chr(10), " ").replace(chr(34), chr(39))}"\n'
        f"triggers: {triggers_yaml}\n"
        f"execution_mode: thinking\n"
    )
    md_body = f"---\n{frontmatter}---\n\n# {name}\n\n{body.strip()}\n"
    (skill_dir / "SKILL.md").write_text(md_body, encoding="utf-8")
    return skill_dir


@tool("skill_create", parse_docstring=True)
def skill_create(
    name: str,
    description: str,
    triggers: Union[list[str], str],
    body: str,
) -> str:
    """Propose a new reusable skill drawn from a successful workflow pattern.

    The skill enters PENDING state and requires human confirmation
    before it is loaded by the agent. Use only after the workflow has
    actually succeeded once and is plausibly reusable in the future.

    Args:
        name: Short kebab-case identifier (3-41 chars, e.g.
            "react-debug-loop"). Must be unique across active and
            pending skills.
        description: One-sentence description of when to use this skill.
        triggers: List of natural-language trigger phrases that should
            cause the skill to be considered. Pass as a JSON array of
            strings.
        body: Markdown body of the skill — the actual instructions /
            workflow. Will be embedded after the YAML frontmatter.
    """
    name_err = _validate_name(name)
    if name_err:
        return json.dumps({"status": "rejected", "error": name_err}, ensure_ascii=False)

    description = (description or "").strip()
    if not description:
        return json.dumps({"status": "rejected",
                           "error": "description must not be empty"}, ensure_ascii=False)

    triggers_list = _coerce_triggers(triggers)

    body = (body or "").strip()
    if len(body) < 30:
        return json.dumps({"status": "rejected",
                           "error": "body too short (<30 chars) — not enough to be reusable"},
                          ensure_ascii=False)

    full_text = f"{description}\n{body}"
    danger = _scan_dangerous(full_text)
    if danger:
        logger.warning("skill_create refused %s due to %s", name, danger)
        return json.dumps({
            "status": "refused",
            "error": f"security: pattern '{danger}' is not allowed in pending skills",
        }, ensure_ascii=False)

    # Reject collisions in either the pending or active directories.
    pending_root = PENDING_DIR
    active_root = pending_root.parent
    if (pending_root / name).exists() or (active_root / name).exists():
        return json.dumps({"status": "exists", "name": name,
                           "error": f"skill {name!r} is already pending or active"},
                          ensure_ascii=False)

    skill_dir = _write_skill(name, description, triggers_list, body, pending_root)

    return json.dumps({
        "status": "pending",
        "name": name,
        "path": str(skill_dir),
        "message": f"Skill {name!r} created in PENDING state. Awaiting user confirmation.",
    }, ensure_ascii=False)

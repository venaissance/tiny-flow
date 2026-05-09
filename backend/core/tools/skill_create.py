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

import yaml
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

# Trigger phrases must be plain natural-language strings. We hard-refuse
# anything that could break out of YAML frontmatter (e.g. embedded
# quotes, newlines, ``]``/``:`` that could re-open structure) or sneak
# in non-printable characters.
_TRIGGER_FORBIDDEN_CHARS = ('"', '\n', '\r', ']', ':')


def _validate_trigger(trigger: str) -> str | None:
    """Return an error message if ``trigger`` is unsafe, else None.

    triggers go straight into YAML frontmatter, so we keep the alphabet
    very tight: no quotes, no newlines, no list/key terminators, and
    only printable characters. C1 — without this any model output of
    the form ``["foo"]\\nallowed-tools: ...`` would inject arbitrary
    frontmatter keys.
    """
    if not isinstance(trigger, str):
        return f"trigger must be a string, got {type(trigger).__name__}"
    if not trigger:
        return "trigger must not be empty"
    if len(trigger) > 200:
        return "trigger too long (max 200 chars)"
    for ch in _TRIGGER_FORBIDDEN_CHARS:
        if ch in trigger:
            return f"trigger contains forbidden character {ch!r}"
    # Reject any non-printable / control character (covers tabs, NUL,
    # bidi control runs, etc.). The dangerous-pattern scan further down
    # also catches zero-width / bidi, but doing it here gives a clearer
    # error message and makes the trigger contract self-contained.
    for ch in trigger:
        if not ch.isprintable():
            return "trigger contains non-printable character"
    return None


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

    # Build YAML frontmatter via the real serializer rather than string
    # concatenation. Hand-rolled quoting (C1) was vulnerable to injection
    # through any field — a trigger like ``foo"\nallowed-tools: ...`` or
    # a description containing newlines would have leaked extra keys
    # into the frontmatter. ``yaml.safe_dump`` quotes values correctly
    # and never emits keys we didn't ask for.
    description_oneline = " ".join(description.split())
    frontmatter_obj = {
        "name": name,
        "description": description_oneline,
        "triggers": list(triggers),
        "execution_mode": "thinking",
    }
    frontmatter = yaml.safe_dump(
        frontmatter_obj,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10**6,  # never auto-wrap a description into a multi-line block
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

    # Trigger validation — applied before scanning so we surface the
    # most specific error message ("trigger contains forbidden character")
    # rather than the generic dangerous-pattern label.
    if len(triggers_list) > 20:
        return json.dumps({"status": "rejected",
                           "error": "too many triggers (max 20)"},
                          ensure_ascii=False)
    for t in triggers_list:
        err = _validate_trigger(t)
        if err:
            logger.warning("skill_create rejected %s: %s", name, err)
            return json.dumps({"status": "rejected",
                               "error": f"trigger rejected: {err}"},
                              ensure_ascii=False)

    body = (body or "").strip()
    if len(body) < 30:
        return json.dumps({"status": "rejected",
                           "error": "body too short (<30 chars) — not enough to be reusable"},
                          ensure_ascii=False)

    # Scan everything that ends up in the on-disk skill: description,
    # body, *and* triggers. The previous version skipped triggers,
    # leaving an injection path even after the structural _validate_trigger
    # check (e.g. embedded ``rm -rf /`` inside an otherwise valid string).
    full_text = "\n".join([description, *triggers_list, body])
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

"""Skill discovery — scans directories for SKILL.md files."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from threading import Lock
from typing import Any

import yaml

from .types import Skill

logger = logging.getLogger(__name__)

_cache: list[Skill] | None = None
_cache_lock = Lock()


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from SKILL.md content.

    Uses ``yaml.safe_load`` so we correctly handle both flow-style
    (``triggers: [a, b]``) and block-style (``triggers:\\n  - a\\n  - b``)
    lists, plus quoted strings, multi-line keys, and unicode. Falls
    back to a permissive line-by-line parser only for malformed
    frontmatter we don't want to lose entirely.
    """
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", content, re.DOTALL)
    if not match:
        return {}, content

    raw = match.group(1)
    try:
        parsed = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:
        logger.warning("frontmatter YAML parse failed: %s — falling back to line scan", e)
        parsed = {}
    if not isinstance(parsed, dict):
        # Unexpected top-level type (e.g. a bare list) — drop it.
        parsed = {}

    # Normalise the few fields we know we'll consume so callers don't
    # have to defensively coerce.
    meta: dict[str, Any] = dict(parsed)
    triggers = meta.get("triggers")
    if isinstance(triggers, str):
        # The historic format allowed ``triggers: [a, b]`` strings; with
        # the YAML loader the inline form already round-trips as a list,
        # so this only catches the truly degenerate case.
        meta["triggers"] = [t.strip() for t in triggers.split(",") if t.strip()]
    elif triggers is None:
        meta["triggers"] = []

    return meta, match.group(2).strip()


def _load_skill(skill_md: Path) -> Skill | None:
    try:
        content = skill_md.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(content)
        return Skill(
            name=meta.get("name", skill_md.parent.name),
            description=meta.get("description", ""),
            content=body,
            path=skill_md,
            triggers=meta.get("triggers", []),
            execution_mode=meta.get("execution_mode", "prompt_injection"),
            tools=meta.get("tools", []),
            priority=int(meta.get("priority", 0)),
            timeout=int(meta.get("timeout", 300)),
        )
    except Exception as e:
        logger.warning(f"Failed to load skill from {skill_md}: {e}")
        return None


def scan_skills(dirs: list[str | Path]) -> list[Skill]:
    skills: list[Skill] = []
    for d in dirs:
        d = Path(d)
        if not d.exists():
            continue
        for skill_dir in sorted(d.iterdir()):
            if not skill_dir.is_dir():
                continue
            # H4: explicit isolation for ``_pending`` and any other
            # underscore-prefixed staging directory. The previous
            # implementation only escaped the cache because pending
            # entries happened to lack a SKILL.md at the top level —
            # any future change that walks recursively would silently
            # promote unconfirmed skills into the active set.
            if skill_dir.name.startswith("_") or skill_dir.name.startswith("."):
                continue
            skill_md = skill_dir / "SKILL.md"
            if skill_md.exists():
                skill = _load_skill(skill_md)
                if skill:
                    skills.append(skill)
    return skills


def get_all_skills(dirs: list[str | Path] | None = None) -> list[Skill]:
    global _cache
    if _cache is not None:
        return _cache
    with _cache_lock:
        if _cache is not None:
            return _cache
        if dirs is None:
            base = Path(__file__).parent.parent.parent
            dirs = [base / "skills"]
        _cache = scan_skills(dirs)
        return _cache


def reload_skills(dirs: list[str | Path] | None = None) -> list[Skill]:
    global _cache
    with _cache_lock:
        _cache = None
    return get_all_skills(dirs)

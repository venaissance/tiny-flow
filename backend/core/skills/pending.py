"""Pending-skills workflow.

The background-review agent can propose new skills, but they don't go
live until a human confirms. Proposals land in ``skills/_pending/<name>/``
and stay there until either ``confirm_skill`` promotes them into the
active ``skills/<name>/`` directory or ``reject_skill`` deletes them.

Confirmation invalidates the registry cache so the active skill set is
refreshed without restarting the process.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BACKEND_ROOT = Path(__file__).parent.parent.parent
PENDING_DIR = _BACKEND_ROOT / "skills" / "_pending"
ACTIVE_DIR = _BACKEND_ROOT / "skills"


def _safe_name(name: str) -> str:
    """Return ``name`` if it looks like a kebab-case slug, else raise.

    Defence in depth — ``skill_create`` already validates this, but
    operations that touch the filesystem (rm/mv) get a second check so
    accidental ``..`` or absolute paths can't slip through.
    """
    import re
    if not re.fullmatch(r"[a-z][a-z0-9-]{2,40}", name or ""):
        raise ValueError(f"unsafe skill name: {name!r}")
    return name


def _read_skill_meta(skill_dir: Path) -> dict[str, Any]:
    md = skill_dir / "SKILL.md"
    if not md.exists():
        return {}
    try:
        from .registry import parse_frontmatter
        meta, _ = parse_frontmatter(md.read_text(encoding="utf-8"))
        return meta
    except Exception:  # noqa: BLE001
        return {}


def list_pending(pending_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return one summary dict per pending skill, sorted by name."""
    base = Path(pending_dir) if pending_dir else PENDING_DIR
    if not base.exists():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        meta = _read_skill_meta(child)
        out.append({
            "name": child.name,
            "description": meta.get("description", ""),
            "triggers": meta.get("triggers", []) or [],
            "execution_mode": meta.get("execution_mode", ""),
            "path": str(child),
        })
    return out


def confirm_skill(name: str, pending_dir: Path | None = None,
                  active_dir: Path | None = None) -> dict[str, Any]:
    """Promote a pending skill into the active skill set.

    Moves ``_pending/<name>/`` to ``skills/<name>/`` and invalidates the
    skill registry cache so subsequent ``get_all_skills`` calls pick up
    the newly active skill.
    """
    name = _safe_name(name)
    pending = (Path(pending_dir) if pending_dir else PENDING_DIR) / name
    active_root = Path(active_dir) if active_dir else ACTIVE_DIR
    target = active_root / name

    if not pending.exists():
        return {"status": "not_found", "name": name}
    if target.exists():
        return {"status": "conflict", "name": name,
                "error": f"active skill {name!r} already exists"}

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(pending), str(target))

    # Invalidate the registry cache so the new skill is picked up
    # immediately without restarting the process.
    try:
        from .registry import reload_skills
        reload_skills()
    except Exception:  # noqa: BLE001
        logger.exception("reload_skills failed after confirming %s", name)

    return {"status": "confirmed", "name": name, "path": str(target)}


def reject_skill(name: str, pending_dir: Path | None = None) -> dict[str, Any]:
    """Delete a pending skill. Idempotent — missing entries return
    ``status='not_found'`` rather than raising."""
    name = _safe_name(name)
    pending = (Path(pending_dir) if pending_dir else PENDING_DIR) / name
    if not pending.exists():
        return {"status": "not_found", "name": name}
    shutil.rmtree(pending)
    return {"status": "rejected", "name": name}

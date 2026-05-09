"""JSON-based memory storage with thread safety.

Self-evolution v1: facts now carry a ``perspective`` axis ("env" vs "user")
so the agent can keep its tool/project knowledge separate from the user's
profile. Each perspective has its own JSON file under ``data/`` to make
inspection, gitignore rules and sync surfaces independent.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Literal, Optional


# Two perspectives we currently track. Kept as a Literal so type checkers
# catch typos like "user "/"environment" before they hit disk.
Perspective = Literal["env", "user"]
VALID_PERSPECTIVES: tuple[str, ...] = ("env", "user")


@dataclass
class Fact:
    """A single memory fact.

    ``perspective`` partitions the store. "env" facts describe how tools,
    projects and the agent itself behave (agent's view of the world).
    "user" facts describe the human (their preferences, communication
    style, expectations). New facts default to "env" for backward
    compatibility with the legacy single-store schema.
    """
    id: str = field(default_factory=lambda: f"fact_{uuid.uuid4().hex[:8]}")
    content: str = ""
    category: str = "context"
    confidence: float = 0.5
    source_thread: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    last_verified: str = field(default_factory=lambda: datetime.now().isoformat())
    access_count: int = 0
    replaced_by: str | None = None
    # Score breakdown: how the confidence was computed. Keys:
    #   explicitness, repetition, consistency — each 0..1
    # The final confidence = 0.3 * explicitness + 0.4 * repetition + 0.3 * consistency.
    # Populated by scorer.score_fact at extraction/merge time.
    score_breakdown: dict = field(default_factory=dict)
    perspective: str = "env"


class MemoryStorage:
    """Thread-safe JSON file storage for memory facts."""

    def __init__(self, file_path: str | Path):
        self.file_path = Path(file_path)
        self._lock = Lock()
        self._ensure_exists()

    def _ensure_exists(self):
        if not self.file_path.exists():
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            self._write({"version": "1.0", "facts": []})

    def _read(self) -> dict:
        try:
            return json.loads(self.file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, FileNotFoundError):
            return {"version": "1.0", "facts": []}

    def _write(self, data: dict):
        # Use a per-call unique tmp filename so two concurrent writers
        # can't collide on the same path (H3). The internal Lock keeps
        # writers within one process serialised, but background-review
        # tasks share a process-wide store, and even a single-thread
        # caller can race itself when an exception leaves a stale .tmp
        # behind. ``os.replace`` is atomic on POSIX so the swap is safe
        # once the new file is fully written.
        tmp = self.file_path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(
                json.dumps(data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.file_path)
        except Exception:
            # Best-effort cleanup of the tmp file if anything goes wrong
            # so we don't leave junk behind.
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def get_facts(self, include_replaced: bool = False) -> list[Fact]:
        with self._lock:
            data = self._read()
            facts = [Fact(**f) for f in data.get("facts", [])]
            if not include_replaced:
                facts = [f for f in facts if f.replaced_by is None]
            return facts

    def add_fact(self, fact: Fact):
        with self._lock:
            data = self._read()
            data["facts"].append(asdict(fact))
            self._write(data)

    def save_facts(self, facts: list[Fact]):
        with self._lock:
            data = self._read()
            data["facts"] = [asdict(f) for f in facts]
            self._write(data)

    def delete_fact(self, fact_id: str) -> bool:
        """Remove a fact by id. Returns True if one was removed."""
        with self._lock:
            data = self._read()
            before = len(data.get("facts", []))
            data["facts"] = [f for f in data.get("facts", []) if f.get("id") != fact_id]
            removed = before - len(data["facts"])
            if removed:
                self._write(data)
            return bool(removed)

    def update_fact(self, fact_id: str, **fields) -> Optional[Fact]:
        """Patch named fields on a fact. Returns the updated Fact, or None
        if the id didn't match anything."""
        with self._lock:
            data = self._read()
            updated: Optional[Fact] = None
            for f in data.get("facts", []):
                if f.get("id") != fact_id:
                    continue
                for k, v in fields.items():
                    if k in f:
                        f[k] = v
                f["last_verified"] = datetime.now().isoformat()
                updated = Fact(**f)
                break
            if updated is not None:
                self._write(data)
            return updated

    def clear_all(self):
        with self._lock:
            self._write({"version": "1.0", "facts": []})

    def apply_decay(self, decay_days: int = 30, decay_factor: float = 0.8):
        with self._lock:
            data = self._read()
            now = datetime.now()
            updated = False
            for f in data.get("facts", []):
                if f.get("replaced_by"):
                    continue
                last = datetime.fromisoformat(f.get("last_verified", now.isoformat()))
                days_old = (now - last).days
                if days_old >= decay_days and f.get("access_count", 0) < 3:
                    cycles = days_old // decay_days
                    f["confidence"] = f.get("confidence", 0.5) * (decay_factor ** cycles)
                    updated = True
            if updated:
                self._write(data)


# ---------------------------------------------------------------------------
# Perspective-aware dual storage
# ---------------------------------------------------------------------------


def _migrate_legacy_store(legacy_path: Path, env_path: Path) -> None:
    """If a pre-v1 ``memory.json`` exists, copy its facts into the env store
    (default perspective) and rename the original to ``.migrated`` so we
    don't run the migration twice. All legacy facts are treated as "env".
    """
    if not legacy_path.exists() or env_path.exists():
        return
    try:
        raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    facts = raw.get("facts", [])
    for fact in facts:
        fact.setdefault("perspective", "env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        json.dumps({"version": "1.0", "facts": facts}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        legacy_path.rename(legacy_path.with_suffix(".json.migrated"))
    except OSError:
        # Best-effort; if rename fails the data is already copied.
        pass


class DualMemoryStorage:
    """Two ``MemoryStorage`` instances behind a perspective-aware facade.

    All call-sites that don't care about perspective continue to see the
    union of both stores. Writes must specify a perspective so we never
    silently lose the env/user distinction.
    """

    def __init__(self, env_path: str | Path, user_path: str | Path):
        self.env_path = Path(env_path)
        self.user_path = Path(user_path)
        self._env = MemoryStorage(self.env_path)
        self._user = MemoryStorage(self.user_path)

    # -- access ----------------------------------------------------------

    def store_for(self, perspective: str) -> MemoryStorage:
        if perspective == "env":
            return self._env
        if perspective == "user":
            return self._user
        raise ValueError(f"unknown perspective: {perspective!r}")

    def get_facts(self, include_replaced: bool = False,
                  perspective: str | None = None) -> list[Fact]:
        if perspective is not None:
            facts = self.store_for(perspective).get_facts(include_replaced)
            for f in facts:
                f.perspective = perspective
            return facts
        env = self._env.get_facts(include_replaced)
        user = self._user.get_facts(include_replaced)
        for f in env:
            f.perspective = "env"
        for f in user:
            f.perspective = "user"
        return env + user

    def add_fact(self, fact: Fact, perspective: str | None = None):
        target = perspective or fact.perspective or "env"
        fact.perspective = target
        self.store_for(target).add_fact(fact)

    def save_facts(self, facts: list[Fact], perspective: str | None = None):
        """Persist ``facts`` into one or both stores.

        If ``perspective`` is given, only that store is rewritten. Otherwise
        we split by ``fact.perspective`` and rewrite both to keep them in
        sync — matching the legacy single-store behaviour.
        """
        if perspective is not None:
            for f in facts:
                f.perspective = perspective
            self.store_for(perspective).save_facts(facts)
            return
        env_facts = [f for f in facts if (f.perspective or "env") == "env"]
        user_facts = [f for f in facts if f.perspective == "user"]
        for f in env_facts:
            f.perspective = "env"
        for f in user_facts:
            f.perspective = "user"
        self._env.save_facts(env_facts)
        self._user.save_facts(user_facts)

    def delete_fact(self, fact_id: str) -> bool:
        return self._env.delete_fact(fact_id) or self._user.delete_fact(fact_id)

    def update_fact(self, fact_id: str, **fields) -> Optional[Fact]:
        for store, perspective in ((self._env, "env"), (self._user, "user")):
            updated = store.update_fact(fact_id, **fields)
            if updated is not None:
                updated.perspective = perspective
                return updated
        return None

    def clear_all(self):
        self._env.clear_all()
        self._user.clear_all()

    def apply_decay(self, decay_days: int = 30, decay_factor: float = 0.8):
        self._env.apply_decay(decay_days, decay_factor)
        self._user.apply_decay(decay_days, decay_factor)


def open_dual_storage(data_dir: str | Path) -> DualMemoryStorage:
    """Build a ``DualMemoryStorage`` rooted under ``data_dir``.

    Performs one-shot migration of any pre-existing ``memory.json`` into
    ``memory_env.json`` so legacy installs don't lose their facts.
    """
    base = Path(data_dir)
    env_path = base / "memory_env.json"
    user_path = base / "memory_user.json"
    legacy = base / "memory.json"
    _migrate_legacy_store(legacy, env_path)
    return DualMemoryStorage(env_path, user_path)

"""Memory engine — orchestrates Extract -> Score -> Merge -> Inject.

Durable cross-thread memory:
  * Persistent JSON storage on disk (``data/memory_env.json`` and
    ``data/memory_user.json``) — survives restarts. A legacy
    ``memory.json`` is migrated into the env store on first start.
  * Two perspectives — env (agent's view of tools/projects) and user
    (the human's profile) — kept in separate files so the user data
    can be gitignored independently of the agent's environment notes.
  * Global scope per perspective — facts extracted in one thread are
    injected into every other thread's system prompt.
  * Confidence decay — stale facts fade unless reinforced.
  * Background extraction — the extraction LLM call never blocks the user.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, Optional

from langchain_core.messages import BaseMessage

from .extractor import extract_facts
from .injector import build_memory_prompt
from .merger import merge_facts
from .scorer import score_facts
from .storage import (
    DualMemoryStorage,
    Fact,
    MemoryStorage,
    open_dual_storage,
)

logger = logging.getLogger(__name__)

_DEFAULT_DATA_DIR = Path(__file__).parent.parent.parent / "data"


class MemoryEngine:
    def __init__(self, storage_path: str | Path | None = None, token_budget: int = 500,
                 min_confidence: float = 0.7, decay_days: int = 30, decay_factor: float = 0.8,
                 extraction_model_name: str = "glm-4-flash",
                 env_token_budget: int = 300, user_token_budget: int = 200):
        # ``storage_path`` is interpreted as a directory. Pre-v1 callers used
        # to pass ``data/memory.json`` directly; we accept that too for
        # backward compatibility (and migrate it).
        if storage_path is None:
            data_dir: Path = _DEFAULT_DATA_DIR
        else:
            p = Path(storage_path)
            data_dir = p if p.is_dir() or not p.suffix else p.parent
        self.storage: DualMemoryStorage = open_dual_storage(data_dir)
        self.token_budget = token_budget
        self.env_token_budget = env_token_budget
        self.user_token_budget = user_token_budget
        self.min_confidence = min_confidence
        self.decay_days = decay_days
        self.decay_factor = decay_factor
        self.extraction_model_name = extraction_model_name
        self._extract_lock = threading.Lock()  # one extraction at a time is plenty

    def inject(self) -> str:
        self.storage.apply_decay(self.decay_days, self.decay_factor)
        facts = self.storage.get_facts()
        return build_memory_prompt(
            facts,
            self.token_budget,
            self.min_confidence,
            env_budget=self.env_token_budget,
            user_budget=self.user_token_budget,
        )

    def process_conversation(self, messages: list[BaseMessage], model: Any, thread_id: str = ""):
        """Background thread form — left for callers that already have a model bound."""
        def _run():
            self._extract_and_save(messages, model, thread_id)

        threading.Thread(target=_run, daemon=True).start()

    def schedule_extraction(self, thread_id: str, graph: Any, config: dict) -> None:
        """Asyncio-friendly entry point: fetches the thread's latest messages
        from the LangGraph checkpointer, extracts facts with our own model
        (from config), merges into the global store. Fire-and-forget."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("MemoryEngine.schedule_extraction outside event loop")
            return
        loop.create_task(self._run(thread_id, graph, config))

    async def _run(self, thread_id: str, graph: Any, config: dict) -> None:
        if self._extract_lock.locked():
            return
        try:
            snapshot = graph.get_state(config)
            messages = list((snapshot.values or {}).get("messages", []))
        except Exception as e:  # noqa: BLE001
            logger.warning("MemoryEngine[%s] get_state failed: %s", thread_id, e)
            return
        if not messages:
            return

        # Import here to avoid circular dependency at module load.
        from core.models.factory import create_chat_model
        model = create_chat_model(name=self.extraction_model_name)

        # Run extraction on a worker thread so we don't block the event loop.
        await asyncio.to_thread(self._extract_and_save, messages, model, thread_id)

    def _extract_and_save(self, messages: list[BaseMessage], model: Any, thread_id: str) -> None:
        if not self._extract_lock.acquire(blocking=False):
            return
        try:
            new_facts = extract_facts(messages, model, thread_id)
            if not new_facts:
                return
            self._merge_into_store(new_facts)
            logger.info(
                "MemoryEngine[%s] +%d facts after merge",
                thread_id, len(new_facts),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("MemoryEngine[%s] pipeline failed: %s", thread_id, e)
        finally:
            self._extract_lock.release()

    def _merge_into_store(self, new_facts: list[Fact]) -> None:
        """Merge ``new_facts`` into the dual store, scoping by perspective so
        a "user" fact never deduplicates against an "env" fact and vice
        versa. Each perspective gets its own scored + merged list and is
        written back independently."""
        by_perspective: dict[str, list[Fact]] = {"env": [], "user": []}
        for f in new_facts:
            target = f.perspective if f.perspective in ("env", "user") else "env"
            f.perspective = target
            by_perspective[target].append(f)

        for perspective, batch in by_perspective.items():
            if not batch:
                continue
            existing = self.storage.get_facts(perspective=perspective)
            scored = score_facts(batch, existing)
            merged = merge_facts(scored, existing)
            self.storage.save_facts(merged, perspective=perspective)

    def write_fact(self, perspective: str, content: str, *,
                   category: str | None = None,
                   source_thread: str = "manual",
                   confidence: float = 0.7) -> Fact:
        """Synchronous external write hook used by the ``memory_write`` tool
        and by the background-review agent. Bypasses extraction (the caller
        already produced the prose) and trusts the confidence the caller
        passed in — we only run merge for dedup/contradiction handling.
        """
        if perspective not in ("env", "user"):
            raise ValueError(f"perspective must be 'env' or 'user', got {perspective!r}")
        cat = category or ("env_general" if perspective == "env" else "user_general")
        fact = Fact(
            content=content,
            category=cat,
            confidence=confidence,
            source_thread=source_thread,
            perspective=perspective,
        )
        existing = self.storage.get_facts(perspective=perspective)
        merged = merge_facts([fact], existing)
        self.storage.save_facts(merged, perspective=perspective)
        return fact

    def get_facts(self, perspective: str | None = None):
        return self.storage.get_facts(perspective=perspective)


# ----------------------------------------------------------------------
# Process-wide singleton
# ----------------------------------------------------------------------

_instance: Optional[MemoryEngine] = None


def get_memory_engine() -> MemoryEngine:
    global _instance
    if _instance is not None:
        return _instance
    # Lazy config load to avoid circular import.
    try:
        from core.models.factory import _load_config
        cfg = (_load_config().get("memory") or {})
    except Exception:
        cfg = {}
    _instance = MemoryEngine(
        token_budget=cfg.get("token_budget", 500),
        env_token_budget=cfg.get("env_token_budget", 300),
        user_token_budget=cfg.get("user_token_budget", 200),
        min_confidence=cfg.get("min_confidence", 0.7),
        decay_days=cfg.get("decay_days", 30),
        decay_factor=cfg.get("decay_factor", 0.8),
        extraction_model_name=cfg.get("extraction_model", "glm-4-flash"),
    )
    return _instance


def reset_memory_engine() -> None:
    """Test hook: clear the singleton so a subsequent ``get_memory_engine``
    rereads config and rebuilds storage. Production code never calls this."""
    global _instance
    _instance = None

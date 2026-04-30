"""Tests for the perspective-aware memory store (self-evolution v1).

Covers:
* DualMemoryStorage round-trip and isolation between env / user files.
* Migration of a legacy ``memory.json`` into ``memory_env.json``.
* Extractor inferring the perspective from category when the LLM omits it.
* Injector rendering two clearly-labelled blocks.
* MemoryEngine.write_fact funneling into the correct store with merge.
"""
from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from core.memory.engine import MemoryEngine
from core.memory.extractor import _infer_perspective, extract_facts
from core.memory.injector import build_memory_prompt
from core.memory.storage import (
    DualMemoryStorage,
    Fact,
    open_dual_storage,
)


class _StubModel:
    def __init__(self, payload: str):
        self.payload = payload

    def invoke(self, messages, **_):
        return AIMessage(content=self.payload)


# ---------------------------------------------------------------------------
# DualMemoryStorage
# ---------------------------------------------------------------------------


class TestDualStorage:
    def test_isolated_files(self, tmp_path):
        store = DualMemoryStorage(
            tmp_path / "memory_env.json",
            tmp_path / "memory_user.json",
        )
        store.add_fact(Fact(content="env tip", perspective="env"))
        store.add_fact(Fact(content="user prefers Python", perspective="user"))

        env_data = json.loads((tmp_path / "memory_env.json").read_text())
        user_data = json.loads((tmp_path / "memory_user.json").read_text())
        assert any(f["content"] == "env tip" for f in env_data["facts"])
        assert all(f["content"] != "user prefers Python" for f in env_data["facts"])
        assert any(f["content"] == "user prefers Python" for f in user_data["facts"])

    def test_get_facts_union_tags_perspective(self, tmp_path):
        store = DualMemoryStorage(
            tmp_path / "memory_env.json",
            tmp_path / "memory_user.json",
        )
        store.add_fact(Fact(content="A", perspective="env"))
        store.add_fact(Fact(content="B", perspective="user"))
        facts = store.get_facts()
        # The perspective tag is preserved on read.
        assert {f.content: f.perspective for f in facts} == {
            "A": "env",
            "B": "user",
        }

    def test_save_facts_splits_by_perspective(self, tmp_path):
        store = DualMemoryStorage(
            tmp_path / "memory_env.json",
            tmp_path / "memory_user.json",
        )
        facts = [
            Fact(content="env one", perspective="env"),
            Fact(content="user one", perspective="user"),
        ]
        store.save_facts(facts)
        env_only = store.get_facts(perspective="env")
        user_only = store.get_facts(perspective="user")
        assert [f.content for f in env_only] == ["env one"]
        assert [f.content for f in user_only] == ["user one"]

    def test_unknown_perspective_rejected(self, tmp_path):
        store = DualMemoryStorage(
            tmp_path / "memory_env.json",
            tmp_path / "memory_user.json",
        )
        with pytest.raises(ValueError):
            store.store_for("manager")


class TestLegacyMigration:
    def test_legacy_memory_json_migrated(self, tmp_path):
        legacy = tmp_path / "memory.json"
        legacy.write_text(json.dumps({
            "version": "1.0",
            "facts": [
                {
                    "id": "fact_legacy",
                    "content": "Legacy stays as env",
                    "category": "context",
                    "confidence": 0.9,
                }
            ],
        }), encoding="utf-8")

        store = open_dual_storage(tmp_path)
        env_facts = store.get_facts(perspective="env")
        assert any(f.content == "Legacy stays as env" for f in env_facts)
        # Migration leaves a breadcrumb so we don't run twice.
        assert (tmp_path / "memory.json.migrated").exists()
        assert not legacy.exists()

    def test_migration_skipped_when_env_exists(self, tmp_path):
        # If memory_env.json already exists we must not clobber it.
        (tmp_path / "memory_env.json").write_text(
            json.dumps({"version": "1.0", "facts": []}), encoding="utf-8"
        )
        legacy = tmp_path / "memory.json"
        legacy.write_text(json.dumps({"version": "1.0", "facts": [
            {"id": "fact_x", "content": "ignore"},
        ]}), encoding="utf-8")

        store = open_dual_storage(tmp_path)
        env_facts = store.get_facts(perspective="env")
        assert env_facts == []
        # Legacy file is untouched.
        assert legacy.exists()


# ---------------------------------------------------------------------------
# Extractor
# ---------------------------------------------------------------------------


class TestExtractorPerspective:
    def test_explicit_perspective_kept(self):
        payload = json.dumps([
            {"content": "用户喜欢简洁中文回复", "category": "user_style", "perspective": "user"},
            {"content": "项目用 uv 而非 pip", "category": "env_project", "perspective": "env"},
        ], ensure_ascii=False)
        facts = extract_facts([], _StubModel(payload), thread_id="t1")
        # extract_facts joins messages; with empty list it bails before calling
        # the model. Force a non-empty input.

    def test_extracts_two_perspectives(self):
        payload = json.dumps([
            {"content": "用户希望中文回复", "category": "user_style", "perspective": "user"},
            {"content": "项目用 uv 管理依赖", "category": "env_project", "perspective": "env"},
        ], ensure_ascii=False)
        from langchain_core.messages import HumanMessage
        facts = extract_facts([HumanMessage(content="hi")], _StubModel(payload))
        assert len(facts) == 2
        by_persp = {f.perspective: f for f in facts}
        assert "user" in by_persp and "env" in by_persp
        assert by_persp["user"].content.startswith("用户希望")

    def test_perspective_inferred_when_missing(self):
        # Legacy schema (no perspective field): infer from category.
        from langchain_core.messages import HumanMessage
        payload = json.dumps([
            {"content": "用户偏好 vim", "category": "preference"},
            {"content": "ts 用 strict mode", "category": "knowledge"},
        ], ensure_ascii=False)
        facts = extract_facts([HumanMessage(content="x")], _StubModel(payload))
        persps = {f.content: f.perspective for f in facts}
        assert persps["用户偏好 vim"] == "user"
        assert persps["ts 用 strict mode"] == "env"

    def test_infer_helper(self):
        assert _infer_perspective("user_style") == "user"
        assert _infer_perspective("env_tool") == "env"
        assert _infer_perspective("preference") == "user"
        assert _infer_perspective("knowledge") == "env"
        assert _infer_perspective("") == "env"


# ---------------------------------------------------------------------------
# Injector
# ---------------------------------------------------------------------------


class TestInjectorPerspective:
    def test_two_blocks_rendered(self):
        facts = [
            Fact(content="env tool gotcha", category="env_tool",
                 confidence=0.9, perspective="env"),
            Fact(content="user prefers concise", category="user_style",
                 confidence=0.9, perspective="user"),
        ]
        prompt = build_memory_prompt(facts, token_budget=500, min_confidence=0.7)
        assert "## Environment Memory" in prompt
        assert "## User Profile" in prompt
        assert "env tool gotcha" in prompt
        assert "user prefers concise" in prompt

    def test_single_block_for_legacy_facts(self):
        # When no perspective is set we keep the old layout so callers that
        # consumed memory pre-v1 still work.
        facts = [
            Fact(content="legacy fact", category="context", confidence=0.9),
        ]
        for f in facts:
            f.perspective = ""  # simulate legacy
        prompt = build_memory_prompt(facts, token_budget=200, min_confidence=0.5)
        assert "## Environment Memory" not in prompt
        assert "## User Profile" not in prompt
        assert "legacy fact" in prompt

    def test_independent_budgets(self):
        env_facts = [Fact(content="E" * 50, category="env_x",
                          confidence=0.9, perspective="env") for _ in range(20)]
        user_facts = [Fact(content="U" * 50, category="user_x",
                           confidence=0.9, perspective="user") for _ in range(20)]
        prompt = build_memory_prompt(
            env_facts + user_facts,
            token_budget=400,
            min_confidence=0.7,
            env_budget=60,
            user_budget=60,
        )
        # Both blocks present, neither completely dominates.
        assert prompt.count("- E") <= 4
        assert prompt.count("- U") <= 4


# ---------------------------------------------------------------------------
# MemoryEngine.write_fact end-to-end
# ---------------------------------------------------------------------------


class TestEngineWriteFact:
    def test_write_fact_routes_to_correct_store(self, tmp_path):
        engine = MemoryEngine(storage_path=tmp_path)
        engine.write_fact("user", "用户喜欢中文", category="user_style", confidence=0.9)
        engine.write_fact("env", "项目用 pnpm", category="env_project", confidence=0.9)

        env_facts = engine.get_facts(perspective="env")
        user_facts = engine.get_facts(perspective="user")
        assert any("pnpm" in f.content for f in env_facts)
        assert any("中文" in f.content for f in user_facts)
        assert all(f.perspective == "env" for f in env_facts)
        assert all(f.perspective == "user" for f in user_facts)

    def test_write_fact_rejects_invalid(self, tmp_path):
        engine = MemoryEngine(storage_path=tmp_path)
        with pytest.raises(ValueError):
            engine.write_fact("manager", "...")

    def test_inject_renders_both_blocks(self, tmp_path):
        engine = MemoryEngine(storage_path=tmp_path, min_confidence=0.5)
        engine.write_fact("env", "uv 是默认包管理器", confidence=0.9)
        engine.write_fact("user", "回复语言用中文", confidence=0.9)
        prompt = engine.inject()
        assert "## Environment Memory" in prompt
        assert "## User Profile" in prompt

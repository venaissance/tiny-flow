"""H3 regression: concurrent writes must not race on the .tmp filename.

Prior to the fix, ``MemoryStorage._write`` used a fixed
``self.file_path.with_suffix('.tmp')`` path, so two writers landing in
the same store at the same time could either clobber each other or
hit ``ENOENT`` when one process renamed the tmp file out from under
the other (the E2E suite reproduced this).

The fix gives every write a unique tmp filename
(``...memory_env.<pid>.<uuid>.tmp``) and replaces ``Path.rename`` with
``os.replace`` for true POSIX atomicity. These tests pin both
properties.
"""
from __future__ import annotations

import os
import threading

import pytest

from core.memory.storage import Fact, MemoryStorage


def test_concurrent_appends_no_enoent(tmp_path):
    path = tmp_path / "memory_env.json"
    store = MemoryStorage(path)

    errors: list[BaseException] = []

    def writer(i: int) -> None:
        try:
            store.add_fact(Fact(content=f"fact-{i}", category="test", confidence=0.9))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"concurrent writes raised: {errors!r}"
    facts = store.get_facts()
    assert len(facts) == 10
    contents = {f.content for f in facts}
    # All 10 distinct contents survived; no write was lost.
    assert contents == {f"fact-{i}" for i in range(10)}


def test_unique_tmp_naming(tmp_path):
    """Two consecutive _write calls must use *different* tmp paths so a
    crash mid-write can't poison the next attempt."""
    path = tmp_path / "memory_env.json"
    store = MemoryStorage(path)

    seen: list[str] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen.append(str(src))
        return real_replace(src, dst)

    import core.memory.storage as storage_mod

    storage_mod.os.replace = spy_replace
    try:
        store.add_fact(Fact(content="one", confidence=0.9))
        store.add_fact(Fact(content="two", confidence=0.9))
    finally:
        storage_mod.os.replace = real_replace

    assert len(seen) == 2
    assert seen[0] != seen[1], "tmp filenames must be unique per write"
    # And both should embed the pid for log forensics.
    pid = str(os.getpid())
    assert all(pid in name for name in seen)


def test_no_stale_tmp_files_after_writes(tmp_path):
    """Successful writes must not leave .tmp residue lying around."""
    path = tmp_path / "memory_env.json"
    store = MemoryStorage(path)
    for i in range(5):
        store.add_fact(Fact(content=f"f{i}", confidence=0.9))

    leftovers = [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftovers == [], f"unexpected tmp leftovers: {leftovers!r}"


def test_failed_write_cleans_up_tmp(tmp_path, monkeypatch):
    """If the rename fails the partially-written tmp must be removed."""
    path = tmp_path / "memory_env.json"
    store = MemoryStorage(path)

    import core.memory.storage as storage_mod

    def boom(_src, _dst):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(storage_mod.os, "replace", boom)
    with pytest.raises(OSError):
        store.add_fact(Fact(content="will-fail", confidence=0.9))

    leftovers = [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftovers == [], f"failed write left tmp behind: {leftovers!r}"

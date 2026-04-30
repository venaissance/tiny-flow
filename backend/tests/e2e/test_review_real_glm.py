"""Real-GLM end-to-end smoke for the self-evolution v1 background-review agent.

Why this exists
---------------
Other tests under ``tests/test_background_review.py`` mock the spawner and only
exercise bookkeeping logic. This file is the opposite: it directly drives
``BackgroundReviewMiddleware._run_review`` against a *real* GLM-4.5-Flash call
(zhipu / bigmodel.cn) and asserts that:

1. The review agent talks to GLM successfully (no 404 / auth / route errors).
2. At least one of memory_write / skill_create tools is actually invoked
   against the real filesystem.
3. ``data/memory_*.json`` and / or ``skills/_pending/<name>/SKILL.md`` carry
   the diff after the run.

Default-skipped via ``RUN_REAL_GLM=1`` so it never burns money on
``pytest`` without explicit opt-in. Run with::

    RUN_REAL_GLM=1 FLOW_REVIEW_MODEL=glm-4.5-flash \
        uv run pytest tests/e2e/test_review_real_glm.py -v -s
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

# Skip-default guard: we never want this to run during regular pytest.
RUN_REAL_GLM = os.getenv("RUN_REAL_GLM") == "1"
HAS_KEY = bool(os.getenv("GLM_API_KEY"))

pytestmark = pytest.mark.skipif(
    not (RUN_REAL_GLM and HAS_KEY),
    reason="Set RUN_REAL_GLM=1 and GLM_API_KEY to run the real-GLM smoke",
)


# ---------------------------------------------------------------------------
# Constructed snapshot — engineered to leave clear "fact" and "skill" signal
# so a small flash model has every chance to surface useful structure.
# ---------------------------------------------------------------------------

def _build_snapshot():
    """A 14-message tail loaded with explicit user preferences and a
    non-trivial PDF-parsing workflow that fell back from PyPDF2 to
    pdfplumber. The agent's memory pass should pick up the user-style
    signals, and the skill pass should propose a "pdf-parse-fallback"
    style workflow."""
    return [
        HumanMessage(
            content=(
                "Please always use Python type hints in any code you write for me. "
                "我喜欢简洁的代码风格，能少一行就少一行，函数尽量短。"
            )
        ),
        AIMessage(
            content=(
                "Got it — I'll annotate every function signature and keep helpers tight. "
                "Anything else about your style I should remember?"
            )
        ),
        HumanMessage(
            content=(
                "Yes: I prefer pytest over unittest, and please reply in Chinese when "
                "I write Chinese, English when I write English. 现在帮我解析这个 PDF "
                "/tmp/report.pdf，把第 3 页的表格数据提出来。"
            )
        ),
        AIMessage(
            content=(
                "好的，我先用 PyPDF2 试试。\n"
                "```python\n"
                "from PyPDF2 import PdfReader\n"
                "reader = PdfReader('/tmp/report.pdf')\n"
                "page = reader.pages[2]\n"
                "text = page.extract_text()\n"
                "```"
            )
        ),
        HumanMessage(content="跑出来了吗？"),
        AIMessage(
            content=(
                "PyPDF2 抽出来的文本表格列对不齐，空格全没了，根本恢复不了表结构。"
                "我换 pdfplumber 试一下。"
            )
        ),
        AIMessage(
            content=(
                "```python\n"
                "import pdfplumber\n"
                "with pdfplumber.open('/tmp/report.pdf') as pdf:\n"
                "    page = pdf.pages[2]\n"
                "    tables = page.extract_tables()\n"
                "```\n"
                "pdfplumber 直接给出 list[list[str]]，列对齐正确。"
            )
        ),
        HumanMessage(content="为什么 PyPDF2 不行？"),
        AIMessage(
            content=(
                "PyPDF2 只做线性文本流提取，没有版面分析；pdfplumber 基于 pdfminer.six "
                "保留字符的 (x,y) 坐标，再按列聚类，所以表格保得住。结论："
                "**PDF 解析任务遇到表格，先试 pdfplumber，再 fallback 到 PyPDF2 做兜底文本**。"
            )
        ),
        HumanMessage(content="OK 把数据存成 csv 给我。"),
        AIMessage(
            content=(
                "```python\n"
                "import csv\n"
                "with open('/tmp/report_p3.csv', 'w', newline='') as f:\n"
                "    csv.writer(f).writerows(tables[0])\n"
                "```\n"
                "已写到 /tmp/report_p3.csv。"
            )
        ),
        HumanMessage(content="完美。下次类似任务你能直接这样做吗？"),
        AIMessage(
            content=(
                "可以——以后对每一个 PDF 表格抽取请求，我会按这个流程跑："
                "**1) 优先 pdfplumber.extract_tables()；"
                "2) 如果空白严重 fallback 到 PyPDF2.extract_text() 配正则切列；"
                "3) 写出前用 csv 模块按行 dump，避免手拼字符串导致引号转义问题**。"
            )
        ),
        HumanMessage(
            content=(
                "好。再确认一下：你以后给我写代码默认 Python 3.12，"
                "类型注解全开，pytest 当测试框架。"
            )
        ),
    ]


# ---------------------------------------------------------------------------
# Helpers to capture before/after diffs of the side-effect surface.
# ---------------------------------------------------------------------------


def _read_memory_facts(data_dir: Path, perspective: str) -> list[dict]:
    p = data_dir / f"memory_{perspective}.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("facts", [])
    except Exception:
        return []


def _list_pending_skills(pending_dir: Path) -> list[str]:
    if not pending_dir.exists():
        return []
    return sorted(c.name for c in pending_dir.iterdir() if c.is_dir())


# ---------------------------------------------------------------------------
# The real test.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_agent_real_glm_smoke():
    """Drive ``_run_review`` directly with a real GLM call and assert
    that *something* (memory or skill) actually got produced."""
    # Late imports so the module-level skip doesn't drag deps in if the
    # gating env vars are absent.
    from core.middleware.background_review import BackgroundReviewMiddleware
    from core.middleware.review_notifications import get_review_bus
    from core.memory.engine import reset_memory_engine
    from core.skills.pending import PENDING_DIR

    backend_root = Path(__file__).resolve().parent.parent.parent
    data_dir = backend_root / "data"
    pending_dir = PENDING_DIR

    # Reset the singleton so the engine re-reads disk state.
    reset_memory_engine()

    print("\n" + "=" * 72)
    print("[smoke] backend_root =", backend_root)
    print("[smoke] data_dir     =", data_dir)
    print("[smoke] pending_dir  =", pending_dir)
    print("[smoke] FLOW_REVIEW_MODEL =", os.getenv("FLOW_REVIEW_MODEL"))
    print("=" * 72)

    # ---- BEFORE ----
    env_before = _read_memory_facts(data_dir, "env")
    user_before = _read_memory_facts(data_dir, "user")
    pending_before = _list_pending_skills(pending_dir)
    print(f"[before] env facts={len(env_before)} user facts={len(user_before)} "
          f"pending skills={pending_before}")

    # ---- RUN ----
    mw = BackgroundReviewMiddleware(memory_nudge_turns=1, skill_nudge_iters=1)
    snapshot = _build_snapshot()

    # Sanity print first message so a human can confirm the snapshot reached us.
    print(f"[smoke] snapshot has {len(snapshot)} messages, first:",
          repr(snapshot[0].content)[:100])

    metadata = {"thread_id": "e2e-smoke"}

    t0 = time.monotonic()
    try:
        await asyncio.wait_for(
            mw._run_review(
                snapshot=snapshot,
                review_memory=True,
                review_skills=True,
                metadata=metadata,
            ),
            # Two ReAct passes, each up to ~15 round-trips against a flash
            # model — empirically 60-180s. Generous bound so we surface real
            # GLM hangs but tolerate normal latency variance.
            timeout=240.0,
        )
    except asyncio.TimeoutError as e:
        pytest.fail(f"_run_review timed out after 240s: {e}")
    except Exception as e:
        import traceback
        print("[smoke] _run_review raised — full traceback:")
        traceback.print_exc()
        pytest.fail(f"_run_review raised: {type(e).__name__}: {e}")
    elapsed = time.monotonic() - t0
    print(f"[smoke] _run_review completed in {elapsed:.1f}s")

    # ---- AFTER ----
    env_after = _read_memory_facts(data_dir, "env")
    user_after = _read_memory_facts(data_dir, "user")
    pending_after = _list_pending_skills(pending_dir)

    new_env = [f for f in env_after if f not in env_before]
    new_user = [f for f in user_after if f not in user_before]
    new_pending = [n for n in pending_after if n not in pending_before]

    print("\n" + "-" * 72)
    print("[after] env facts =", len(env_after),
          f"(+{len(new_env)} new)")
    for f in new_env:
        print("   - env:", f.get("category"), "::", f.get("content"))
    print("[after] user facts =", len(user_after),
          f"(+{len(new_user)} new)")
    for f in new_user:
        print("   - user:", f.get("category"), "::", f.get("content"))
    print("[after] pending skills =", pending_after,
          f"(+{len(new_pending)} new)")
    for name in new_pending:
        skill_md = pending_dir / name / "SKILL.md"
        if skill_md.exists():
            print(f"   --- {name}/SKILL.md (first 800 chars) ---")
            print(skill_md.read_text(encoding="utf-8")[:800])
            print(f"   --- end {name} ---")
    print("-" * 72)

    # ---- Bus event ----
    bus = get_review_bus()
    drained = bus.drain("e2e-smoke")
    print("[bus] drained events =", drained)

    # ---- Assertions ----
    # We allow EITHER memory facts OR a skill to be the deliverable; if the
    # model decided the snapshot wasn't worth recording it would have said so
    # but produced nothing, in which case the tooling chain still worked but
    # the prompt may need stronger signal — surface that as an xfail-like soft
    # diagnostic, not a hard pass.
    produced_anything = (
        len(new_env) > 0 or len(new_user) > 0 or len(new_pending) > 0
    )
    print("[smoke] produced_anything =", produced_anything)

    assert drained, (
        "Review bus should have at least one review_complete event after a "
        "real GLM run; got none. Likely indicates GLM call failed silently."
    )
    review_event = drained[-1]
    assert review_event.get("type") == "review_complete", review_event

    # Hard requirement: the bus event must reflect a real run (passes_run
    # is non-empty) regardless of whether the model chose to write anything.
    assert review_event.get("passes_run"), (
        f"review_complete event lacks passes_run: {review_event}"
    )

    # Strong assertion (per task brief): at least one memory fact or one
    # pending skill must have been produced. If the model chose to be
    # conservative and produced nothing, fail loudly so the snapshot can be
    # tuned — that's the whole point of an E2E smoke.
    assert produced_anything, (
        "Real GLM call succeeded but produced ZERO memory facts and ZERO "
        "pending skills. Tool chain is up; snapshot signal needs strengthening."
    )

    # Cleanup of pending skills we created so the worktree stays tidy.
    for name in new_pending:
        try:
            shutil.rmtree(pending_dir / name)
            print(f"[cleanup] removed pending/{name}")
        except Exception as e:  # noqa: BLE001
            print(f"[cleanup] failed to remove pending/{name}: {e}")

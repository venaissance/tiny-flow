"use client";

import { ArrowLeft, CheckCircle2, Loader2, RefreshCw, XCircle } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import type { PendingSkill } from "@/lib/types";

interface PendingState {
  loading: boolean;
  items: PendingSkill[];
  error: string | null;
  busy: Record<string, "confirm" | "reject" | undefined>;
  toast: { kind: "success" | "error"; text: string } | null;
}

const initialState: PendingState = {
  loading: true,
  items: [],
  error: null,
  busy: {},
  toast: null,
};

export default function PendingSkillsPage() {
  const [state, setState] = useState<PendingState>(initialState);

  const refresh = useCallback(async () => {
    setState((s) => ({ ...s, loading: true, error: null }));
    try {
      const r = await fetch("/api/skills/pending", { cache: "no-store" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      const items: PendingSkill[] = Array.isArray(data?.items) ? data.items : [];
      setState((s) => ({ ...s, loading: false, items, error: null }));
    } catch (e) {
      setState((s) => ({
        ...s,
        loading: false,
        error: e instanceof Error ? e.message : "fetch failed",
      }));
    }
  }, []);

  useEffect(() => {
    refresh().catch(() => {});
  }, [refresh]);

  const act = useCallback(
    async (name: string, kind: "confirm" | "reject") => {
      setState((s) => ({ ...s, busy: { ...s.busy, [name]: kind }, toast: null }));
      try {
        const r = await fetch(`/api/skills/${kind}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        setState((s) => ({
          ...s,
          items: s.items.filter((i) => i.name !== name),
          busy: { ...s.busy, [name]: undefined },
          toast: {
            kind: "success",
            text:
              kind === "confirm"
                ? `已激活 ${name}`
                : `已删除 ${name}`,
          },
        }));
      } catch (e) {
        setState((s) => ({
          ...s,
          busy: { ...s.busy, [name]: undefined },
          toast: {
            kind: "error",
            text: `操作失败: ${e instanceof Error ? e.message : String(e)}`,
          },
        }));
      }
    },
    [],
  );

  return (
    <div className="mx-auto max-w-3xl px-6 py-10">
      <div className="mb-6 flex items-center justify-between">
        <Link
          href="/workspace"
          className="flex items-center gap-1 text-sm text-[var(--color-ink-soft)] hover:text-[var(--color-ink)]"
        >
          <ArrowLeft className="h-4 w-4" /> 返回工作区
        </Link>
        <button
          type="button"
          onClick={() => refresh().catch(() => {})}
          className="flex items-center gap-1 rounded-md border border-[var(--color-rule)] px-2.5 py-1 text-xs hover:bg-[var(--color-rule)]/30"
        >
          <RefreshCw className="h-3 w-3" /> 刷新
        </button>
      </div>

      <h1 className="mb-2 font-display text-2xl">技能审核队列</h1>
      <p className="mb-6 text-sm text-[var(--color-ink-soft)]">
        以下技能由背景审查 agent 自动提议，需要你确认后才会激活。
        被拒绝的技能会从队列中删除，不会进入运行时。
      </p>

      {state.toast && (
        <div
          role="status"
          className={`mb-4 rounded-md border px-3 py-2 text-sm ${
            state.toast.kind === "success"
              ? "border-emerald-300 bg-emerald-50 text-emerald-900"
              : "border-rose-300 bg-rose-50 text-rose-900"
          }`}
        >
          {state.toast.text}
        </div>
      )}

      {state.loading && (
        <div className="flex items-center gap-2 text-sm text-[var(--color-ink-soft)]">
          <Loader2 className="h-4 w-4 animate-spin" /> 加载中…
        </div>
      )}

      {state.error && !state.loading && (
        <div className="rounded-md border border-rose-300 bg-rose-50 px-3 py-2 text-sm text-rose-900">
          加载失败: {state.error}
        </div>
      )}

      {!state.loading && !state.error && state.items.length === 0 && (
        <div className="rounded-md border border-dashed border-[var(--color-rule)] px-4 py-8 text-center text-sm text-[var(--color-ink-soft)]">
          目前没有待审核的技能。
        </div>
      )}

      <ul className="space-y-3">
        {state.items.map((skill) => {
          const busy = state.busy[skill.name];
          return (
            <li
              key={skill.name}
              className="rounded-md border border-[var(--color-rule)] bg-[var(--color-paper)] p-4"
            >
              <div className="mb-1 flex items-center gap-2">
                <span className="font-mono text-sm font-semibold">{skill.name}</span>
                {skill.execution_mode && (
                  <span className="rounded-full border border-[var(--color-rule)] px-1.5 py-px text-[10px] uppercase tracking-wide text-[var(--color-ink-soft)]">
                    {skill.execution_mode}
                  </span>
                )}
              </div>
              <p className="mb-2 text-sm text-[var(--color-ink)]">{skill.description}</p>
              {skill.triggers?.length > 0 && (
                <div className="mb-3 flex flex-wrap gap-1">
                  {skill.triggers.map((t, i) => (
                    <span
                      key={`${skill.name}-trig-${i}`}
                      className="rounded-sm bg-[var(--color-rule)]/30 px-1.5 py-0.5 text-[11px] text-[var(--color-ink-soft)]"
                    >
                      {t}
                    </span>
                  ))}
                </div>
              )}
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={Boolean(busy)}
                  onClick={() => act(skill.name, "confirm")}
                  className="flex items-center gap-1 rounded-md border border-emerald-300 bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-900 transition hover:bg-emerald-100 disabled:opacity-60"
                >
                  {busy === "confirm" ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <CheckCircle2 className="h-3 w-3" />
                  )}
                  确认
                </button>
                <button
                  type="button"
                  disabled={Boolean(busy)}
                  onClick={() => act(skill.name, "reject")}
                  className="flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-2.5 py-1 text-xs font-semibold text-rose-900 transition hover:bg-rose-100 disabled:opacity-60"
                >
                  {busy === "reject" ? (
                    <Loader2 className="h-3 w-3 animate-spin" />
                  ) : (
                    <XCircle className="h-3 w-3" />
                  )}
                  拒绝
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

"use client";

import { Brain, Sparkles, X } from "lucide-react";
import Link from "next/link";
import { useEffect } from "react";

import type { ReviewNotice } from "@/lib/types";
import { cn } from "@/lib/utils";

interface Props {
  notices: ReviewNotice[];
  pendingSkillCount: number;
  onDismiss: (id: string) => void;
}

const AUTO_DISMISS_MS = 8000;

/**
 * Inline toast stack for self-evolution events.
 *
 * We render a fixed-position stack in the bottom-right of the workspace.
 * Each toast self-dismisses after ~8s; users can also close manually.
 * Skill-pending toasts link to /skills/pending so the proposal can be
 * reviewed.
 */
export function SelfEvolutionToaster({ notices, pendingSkillCount, onDismiss }: Props) {
  // Auto-dismiss any notice after AUTO_DISMISS_MS.
  useEffect(() => {
    if (!notices.length) return;
    const timers = notices.map((n) =>
      window.setTimeout(() => onDismiss(n.id), AUTO_DISMISS_MS),
    );
    return () => {
      for (const t of timers) window.clearTimeout(t);
    };
  }, [notices, onDismiss]);

  if (!notices.length && pendingSkillCount === 0) return null;

  return (
    <div className="pointer-events-none fixed bottom-6 right-6 z-50 flex w-[320px] flex-col gap-2">
      {pendingSkillCount > 0 && (
        <Link
          href="/skills/pending"
          className={cn(
            "pointer-events-auto group flex items-center gap-3 rounded-md border border-[var(--color-rule)]",
            "bg-[var(--color-paper)] px-3 py-2 text-sm shadow-md transition-all hover:shadow-lg",
          )}
        >
          <Sparkles className="h-4 w-4 text-amber-500" />
          <div className="flex-1">
            <div className="font-semibold">{pendingSkillCount} 个新技能待审核</div>
            <div className="text-xs text-[var(--color-ink-soft)]">点击查看 →</div>
          </div>
        </Link>
      )}

      {notices.map((n) => (
        <div
          key={n.id}
          role="status"
          aria-live="polite"
          className={cn(
            "pointer-events-auto flex items-start gap-3 rounded-md border border-[var(--color-rule)]",
            "bg-[var(--color-paper)] px-3 py-2 text-sm shadow-md animate-step-in",
          )}
        >
          <Brain className="mt-0.5 h-4 w-4 text-violet-500" />
          <div className="flex-1">
            <div className="font-semibold">背景审查完成</div>
            <div className="text-xs text-[var(--color-ink-soft)]">
              {n.memoriesAdded > 0 && <>已记住 {n.memoriesAdded} 条事实</>}
              {n.memoriesAdded > 0 && n.skillsProposed > 0 && <> · </>}
              {n.skillsProposed > 0 && <>{n.skillsProposed} 个技能待审</>}
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭通知"
            onClick={() => onDismiss(n.id)}
            className="rounded-sm p-0.5 text-[var(--color-ink-soft)] hover:bg-[var(--color-rule)]/30"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      ))}
    </div>
  );
}

import { tr } from "@/i18n";
import { bilingual, useLocale } from "@/i18n/locale";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ExternalLink, Gauge, Loader2, Minimize2, SlidersHorizontal } from "lucide-react";
import { cn } from "@/components/ui/cn";
import { useEvents } from "@/stores/events";
import { useUi } from "@/stores/ui";

function fmtTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n < 1000) return String(Math.round(n));
  if (n < 1_000_000) return `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

function ContextRing({ pct, tone }: { pct: number; tone: string }) {
  const clamped = Math.min(100, Math.max(0, pct));
  const r = 4.6;
  const c = 2 * Math.PI * r;
  const offset = c * (1 - clamped / 100);
  return (
    <svg width={12} height={12} viewBox="0 0 12 12" aria-hidden="true" className={cn("shrink-0 -rotate-90", tone)}>
      <circle cx={6} cy={6} r={r} fill="none" stroke="currentColor" strokeOpacity={0.22} strokeWidth={1.6} />
      <circle
        cx={6}
        cy={6}
        r={r}
        fill="none"
        stroke="currentColor"
        strokeWidth={1.6}
        strokeLinecap="round"
        strokeDasharray={c}
        strokeDashoffset={offset}
      />
    </svg>
  );
}

export function TokenUsagePill({ runId }: { runId: string }) {
  useLocale();
  const usage = useEvents((s) => (runId ? s.byRun[runId]?.usage : undefined));
  const compaction = useEvents((s) => (runId ? s.byRun[runId]?.compaction : null));
  const compacting = useEvents((s) => Boolean(runId && s.byRun[runId]?.compacting));
  const status = useEvents((s) => (runId ? s.byRun[runId]?.status ?? "idle" : "idle"));
  const openInspectorTab = useUi((s) => s.openInspectorTab);
  const [open, setOpen] = useState(false);
  const [budgetOpen, setBudgetOpen] = useState(false);
  const [savingBudget, setSavingBudget] = useState(false);
  const [maxStepsInput, setMaxStepsInput] = useState("0");
  const [maxTokensInput, setMaxTokensInput] = useState("0");
  const [maxCostInput, setMaxCostInput] = useState("0");
  const [popoverStyle, setPopoverStyle] = useState<{ left: number; bottom: number; width: number } | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);

  const updatePosition = useCallback(() => {
    const el = containerRef.current;
    if (!el || typeof window === "undefined") return;
    const rect = el.getBoundingClientRect();
    const width = Math.min(260, Math.max(180, Math.round(window.innerWidth * 0.84)));
    const margin = 10;
    const left = Math.min(
      Math.max(margin, rect.right - width),
      Math.max(margin, window.innerWidth - width - margin),
    );
    const bottom = Math.max(margin, window.innerHeight - rect.top + 8);
    setPopoverStyle({ left, bottom, width });
  }, []);

  useLayoutEffect(() => {
    if (!open) {
      setPopoverStyle(null);
      return;
    }
    updatePosition();
    const onScroll = (event: Event) => {
      if (popoverRef.current?.contains(event.target as Node | null)) return;
      updatePosition();
    };
    window.addEventListener("resize", updatePosition);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      window.removeEventListener("resize", updatePosition);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [open, updatePosition]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (
        target &&
        !containerRef.current?.contains(target) &&
        !popoverRef.current?.contains(target)
      ) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open]);

  useEffect(() => {
    setOpen(false);
    setBudgetOpen(false);
  }, [runId]);

  useEffect(() => {
    if (!open) return;
    const lim = usage?.budget_limits;
    setMaxStepsInput(String(lim?.max_steps ?? 0));
    setMaxTokensInput(String(lim?.max_tokens ?? 0));
    setMaxCostInput(String(lim?.max_cost_usd ?? 0));
  }, [open, usage?.budget_limits?.max_steps, usage?.budget_limits?.max_tokens, usage?.budget_limits?.max_cost_usd]);

  if (!runId || !usage) return null;

  const nonNeg = (v: unknown) => {
    const n = Number(v ?? 0);
    return Number.isFinite(n) && n > 0 ? n : 0;
  };
  const prompt = nonNeg(usage.prompt_tokens);
  const completion = nonNeg(usage.completion_tokens);
  const cached = nonNeg(usage.cached_tokens);
  const total = prompt + completion;
  const calls = nonNeg(usage.calls);
  const lastPrompt = nonNeg(usage.last_turn_prompt_tokens);
  const ctxWindow = nonNeg(usage.context_window);
  const hasUsage = total > 0 || lastPrompt > 0 || Boolean(compaction);
  if (!hasUsage) return null;
  const busy = status === "running" || status === "waiting_for_human";

  const hasCtx = ctxWindow > 0 && lastPrompt > 0;
  const ctxPct = hasCtx ? Math.round((lastPrompt / ctxWindow) * 1000) / 10 : 0;
  const breakdown = usage.context_breakdown;
  const bdTotal = breakdown
    ? nonNeg(breakdown.system_tokens) +
      nonNeg(breakdown.skills_tokens) +
      nonNeg(breakdown.history_tokens) +
      nonNeg(breakdown.tools_tokens)
    : 0;
  const bdSegments = bdTotal > 0 && breakdown
    ? [
        {
          key: "system",
          label: bilingual("系统提示", "System"),
          tokens: nonNeg(breakdown.system_tokens),
          color: "bg-slate-400 dark:bg-slate-500",
          dot: "bg-slate-400 dark:bg-slate-500",
        },
        {
          key: "skills",
          label: bilingual("挂载技能", "Skills"),
          tokens: nonNeg(breakdown.skills_tokens),
          color: "bg-teal",
          dot: "bg-teal",
        },
        {
          key: "history",
          label: bilingual("对话历史", "History"),
          tokens: nonNeg(breakdown.history_tokens),
          color: "bg-accent",
          dot: "bg-accent",
        },
        {
          key: "tools",
          label: bilingual("工具与证据", "Tools & evidence"),
          tokens: nonNeg(breakdown.tools_tokens),
          color: "bg-amber",
          dot: "bg-amber",
        },
      ].filter((seg) => seg.tokens > 0)
    : [];
  const barWidth = Math.min(100, Math.max(0, ctxPct));
  const toneText = ctxPct >= 90 ? "text-danger" : ctxPct >= 75 ? "text-amber" : "text-tx2";
  const toneBar = ctxPct >= 90 ? "bg-danger" : ctxPct >= 75 ? "bg-amber" : "bg-accent";
  const toneRing = ctxPct >= 90 ? "text-danger" : ctxPct >= 75 ? "text-amber" : "text-accent";
  const cachePct = prompt > 0 && cached > 0 ? Math.min(100, Math.round((cached / prompt) * 100)) : 0;
  const estimatedCost =
    typeof usage.estimated_cost_usd === "number" &&
    Number.isFinite(usage.estimated_cost_usd) &&
    usage.estimated_cost_usd >= 0
      ? usage.estimated_cost_usd
      : null;

  const summaryTitle = hasCtx
    ? tr("上下文 {0} / {1}（{2}%）· 累计 {3} tokens", fmtTokens(lastPrompt), fmtTokens(ctxWindow), ctxPct.toFixed(1), fmtTokens(total))
    : tr("累计 {0} tokens · {1} 次请求", fmtTokens(total), calls);

  return (
    <div ref={containerRef} className="relative shrink-0">
      <button
        type="button"
        aria-expanded={open}
        aria-label={tr("Token 与上下文用量")}
        title={summaryTitle}
        onClick={() => setOpen((v) => !v)}
        className={cn(
          "inline-flex h-[23px] items-center gap-1 rounded-md border border-line bg-panel2 px-1.5 font-mono text-[10px] transition-colors hover:border-accent/35 hover:text-tx",
          open ? "border-accent/45 text-tx" : toneText
        )}
      >
        {hasCtx ? <ContextRing pct={ctxPct} tone={toneRing} /> : <Gauge size={11} strokeWidth={1.7} className="shrink-0 text-accent" />}
        <span>{hasCtx ? `${ctxPct >= 10 ? Math.round(ctxPct) : ctxPct.toFixed(1)}%` : fmtTokens(total)}</span>
        {hasCtx && total > 0 && (
          <span className="hidden text-tx3 @[560px]:inline">· {fmtTokens(total)}</span>
        )}
      </button>

      {open && popoverStyle && typeof document !== "undefined" && createPortal(
        <div
          ref={popoverRef}
          role="dialog"
          aria-label={tr("Token 与上下文用量")}
          style={{ left: popoverStyle.left, bottom: popoverStyle.bottom, width: popoverStyle.width }}
          className="fixed z-[80] max-h-[calc(100dvh-20px)] overflow-y-auto rounded-lg border border-line-strong bg-[var(--jh-popover)] p-2.5 shadow-[var(--shadow-overlay)]"
        >
            <div className="flex items-center justify-between gap-2 pb-1.5 text-[10.5px]">
              <span className="font-medium text-tx">{tr("Token 与上下文用量")}</span>
              <span className="font-mono text-[9.5px] text-tx3">{tr("{0} 次请求", calls)}</span>
            </div>

            {hasCtx && (
              <div className="mb-2 rounded-md border border-line bg-panel2/80 px-2 py-1.5">
                <div className="flex items-center justify-between text-[10px]">
                  <span className="text-tx3">
                    {tr("上下文占用")}
                    {usage.context_window_estimated ? ` (${tr("估算")})` : ""}
                  </span>
                  <b className={cn("font-mono", toneText)}>{ctxPct.toFixed(1)}%</b>
                </div>
                <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-line">
                  <div className={cn("h-full rounded-full transition-all duration-300", toneBar)} style={{ width: `${barWidth}%` }} />
                </div>
                <div className="mt-1 flex justify-between font-mono text-[9.5px] text-tx3">
                  <span>{tr("最近一轮")} {fmtTokens(lastPrompt)}</span>
                  <span>{tr("窗口")} {fmtTokens(ctxWindow)}</span>
                </div>
                {bdSegments.length > 0 && (
                  <div className="mt-2 border-t border-line/70 pt-1.5" data-context-breakdown>
                    <div className="flex items-center justify-between text-[9.5px] text-tx3">
                      <span>{bilingual("上下文占比分解", "Context composition")}</span>
                      <span className="font-mono">{fmtTokens(bdTotal)}</span>
                    </div>
                    <div className="mt-1 flex h-1.5 w-full overflow-hidden rounded-full bg-line">
                      {bdSegments.map((seg) => (
                        <div
                          key={seg.key}
                          className={cn("h-full transition-all duration-300", seg.color)}
                          style={{ width: `${Math.max(2, (seg.tokens / bdTotal) * 100)}%` }}
                          title={`${seg.label}: ${fmtTokens(seg.tokens)} (${Math.round((seg.tokens / bdTotal) * 100)}%)`}
                        />
                      ))}
                    </div>
                    <div className="mt-1.5 grid grid-cols-2 gap-x-2 gap-y-0.5 text-[9.5px]">
                      {bdSegments.map((seg) => {
                        const pct = Math.round((seg.tokens / bdTotal) * 100);
                        return (
                          <div key={seg.key} className="flex items-center justify-between gap-1 text-tx3">
                            <span className="inline-flex min-w-0 items-center gap-1 truncate">
                              <span className={cn("h-1.5 w-1.5 shrink-0 rounded-full", seg.dot)} />
                              <span className="truncate">{seg.label}</span>
                            </span>
                            <span className="shrink-0 font-mono text-tx2">
                              {fmtTokens(seg.tokens)} · {pct}%
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>
            )}

            <div className="space-y-0.5 rounded-md border border-line bg-panel2/60 px-2 py-1.5 text-[10px]">
              <div className="flex justify-between text-tx3">
                <span>{tr("输入 Token")}</span>
                <b className="font-mono text-tx2">{fmtTokens(prompt)}</b>
              </div>
              <div className="flex justify-between text-tx3">
                <span>{tr("输出 Token")}</span>
                <b className="font-mono text-tx2">{fmtTokens(completion)}</b>
              </div>
              <div className="flex justify-between text-tx3">
                <span>{tr("缓存命中")}</span>
                <b className="font-mono text-tx2">
                  {fmtTokens(cached)}
                  {cachePct > 0 ? ` (${cachePct}%)` : ""}
                </b>
              </div>
              <div className="flex justify-between border-t border-line/70 pt-1 text-tx3">
                <span>{tr("累计总计")}</span>
                <b className="font-mono text-tx">{fmtTokens(total)}</b>
              </div>
              {estimatedCost !== null && (
                <div className="flex justify-between text-tx3">
                  <span>{tr("估算费用")}</span>
                  <b className="font-mono text-tx">${estimatedCost.toFixed(4)}</b>
                </div>
              )}
              {compaction && (
                <div className="flex items-center justify-between gap-2 border-t border-line/70 pt-1 text-tx3">
                  <span className="shrink-0">{tr("上下文压缩")}</span>
                  <b className="min-w-0 truncate font-mono text-accent">
                    {tr("已折叠 {0} 条 · ×{1}", compaction.coveredMessages, compaction.compactionCount)}
                  </b>
                </div>
              )}
            </div>

            <div className="mt-2 rounded-md border border-line bg-panel2/50 px-2 py-1.5 text-[10px]">
              <button
                type="button"
                data-toggle-budget-editor
                onClick={() => setBudgetOpen((v) => !v)}
                className="flex w-full items-center justify-between gap-1 text-left text-tx2 hover:text-tx"
              >
                <span className="inline-flex items-center gap-1 font-medium">
                  <SlidersHorizontal size={10.5} className="text-accent" />
                  {tr("预算护栏上限")}
                </span>
                <span className="font-mono text-[9.5px] text-tx3">
                  {(usage.budget_limits?.max_steps ?? 0) > 0
                    ? tr("{0} 步", usage.budget_limits?.max_steps ?? 0)
                    : tr("不限")}
                  {(usage.budget_limits?.max_tokens ?? 0) > 0
                    ? ` · ${fmtTokens(usage.budget_limits?.max_tokens ?? 0)}`
                    : ""}
                  {(usage.budget_limits?.max_cost_usd ?? 0) > 0
                    ? ` · $${Number(usage.budget_limits?.max_cost_usd).toFixed(2)}`
                    : ""}
                </span>
              </button>
              {budgetOpen && (
                <div className="mt-1.5 flex flex-col gap-1.5 border-t border-line/70 pt-1.5">
                  <label className="flex items-center justify-between gap-2">
                    <span className="text-tx3">{tr("单轮步数 (0=不限)")}</span>
                    <input
                      type="number"
                      min={0}
                      max={10000}
                      value={maxStepsInput}
                      onChange={(e) => setMaxStepsInput(e.target.value)}
                      className="h-7 max-sm:h-8 w-24 rounded-md border border-line-strong bg-bg px-2 text-right font-mono text-[11px] text-tx outline-none transition-[border-color,box-shadow] focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)]"
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2">
                    <span className="text-tx3">{tr("Token 上限 (0=不限)")}</span>
                    <input
                      type="number"
                      min={0}
                      step={10000}
                      value={maxTokensInput}
                      onChange={(e) => setMaxTokensInput(e.target.value)}
                      className="h-7 max-sm:h-8 w-24 rounded-md border border-line-strong bg-bg px-2 text-right font-mono text-[11px] text-tx outline-none transition-[border-color,box-shadow] focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)]"
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2">
                    <span className="text-tx3">{tr("费用 USD (0=不限)")}</span>
                    <input
                      type="number"
                      min={0}
                      step="0.5"
                      value={maxCostInput}
                      onChange={(e) => setMaxCostInput(e.target.value)}
                      className="h-7 max-sm:h-8 w-24 rounded-md border border-line-strong bg-bg px-2 text-right font-mono text-[11px] text-tx outline-none transition-[border-color,box-shadow] focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)]"
                    />
                  </label>
                  <button
                    type="button"
                    data-save-budget-btn
                    disabled={savingBudget}
                    onClick={async () => {
                      setSavingBudget(true);
                      try {
                        const ok = await useEvents.getState().updateRunBudget(runId, {
                          max_steps: Math.max(0, Math.min(10000, Math.round(Number(maxStepsInput) || 0))),
                          max_tokens: Math.max(0, Math.round(Number(maxTokensInput) || 0)),
                          max_cost_usd: Math.max(0, Number(maxCostInput) || 0),
                        });
                        if (ok) setBudgetOpen(false);
                      } finally {
                        setSavingBudget(false);
                      }
                    }}
                    className="inline-flex h-6 items-center justify-center gap-1 rounded border border-accent/40 bg-accent/12 text-[10px] font-medium text-accent hover:bg-accent/20 disabled:opacity-50"
                  >
                    {savingBudget ? <Loader2 size={10} className="animate-spin" /> : <Check size={10} />}
                    <span>{tr("应用预算上限")}</span>
                  </button>
                </div>
              )}
            </div>

            <div className="mt-2 flex items-center gap-1.5">
              <button
                type="button"
                data-compact-context-btn
                disabled={busy || compacting}
                title={busy ? tr("任务执行中，请等待本轮结束后再手动压缩") : tr("将较早对话压缩为摘要，释放上下文窗口")}
                onClick={() => {
                  void useEvents.getState().compactContext(runId);
                }}
                className="inline-flex h-[26px] min-w-0 flex-1 items-center justify-center gap-1 whitespace-nowrap rounded-md border border-accent/35 bg-accent/10 px-2 text-[10.5px] font-medium text-accent transition-colors hover:bg-accent/18 disabled:opacity-45"
              >
                {compacting ? (
                  <Loader2 size={11} className="shrink-0 animate-spin" />
                ) : (
                  <Minimize2 size={11} strokeWidth={1.7} className="shrink-0" />
                )}
                <span className="truncate">{compacting ? tr("压缩中…") : tr("压缩上下文")}</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  openInspectorTab("usage", runId);
                }}
                className="inline-flex h-[26px] shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-md border border-line bg-panel2 px-2 text-[10.5px] text-tx2 transition-colors hover:border-accent/40 hover:text-tx"
                title={tr("展开完整用量面板")}
              >
                <span>{tr("详情")}</span>
                <ExternalLink size={11} strokeWidth={1.7} className="shrink-0" />
              </button>
            </div>
          </div>,
        document.body,
      )}
    </div>
  );
}

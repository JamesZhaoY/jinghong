import { tr } from "@/i18n";
import { useEffect, useState } from "react";
import { ExternalLink, Gauge } from "lucide-react";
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
  const usage = useEvents((s) => (runId ? s.byRun[runId]?.usage : undefined));
  const openInspectorTab = useUi((s) => s.openInspectorTab);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [open]);

  useEffect(() => {
    setOpen(false);
  }, [runId]);

  if (!runId || !usage) return null;

  const prompt = Number(usage.prompt_tokens ?? 0) || 0;
  const completion = Number(usage.completion_tokens ?? 0) || 0;
  const cached = Number(usage.cached_tokens ?? 0) || 0;
  const total = prompt + completion;
  const calls = Number(usage.calls ?? 0) || 0;
  const lastPrompt = Number(usage.last_turn_prompt_tokens ?? 0) || 0;
  const ctxWindow = Number(usage.context_window ?? 0) || 0;
  const hasUsage = calls > 0 || total > 0 || lastPrompt > 0;
  if (!hasUsage) return null;

  const hasCtx = ctxWindow > 0;
  const ctxPct = hasCtx ? Math.round((lastPrompt / ctxWindow) * 1000) / 10 : 0;
  const barWidth = Math.min(100, Math.max(0, ctxPct));
  const toneText = ctxPct >= 90 ? "text-danger" : ctxPct >= 75 ? "text-amber" : "text-tx2";
  const toneBar = ctxPct >= 90 ? "bg-danger" : ctxPct >= 75 ? "bg-amber" : "bg-accent";
  const toneRing = ctxPct >= 90 ? "text-danger" : ctxPct >= 75 ? "text-amber" : "text-accent";
  const cachePct = prompt > 0 && cached > 0 ? Math.min(100, Math.round((cached / prompt) * 100)) : 0;

  const summaryTitle = hasCtx
    ? tr("上下文 {0} / {1}（{2}%）· 累计 {3} tokens", fmtTokens(lastPrompt), fmtTokens(ctxWindow), ctxPct.toFixed(1), fmtTokens(total))
    : tr("累计 {0} tokens · {1} 次请求", fmtTokens(total), calls);

  return (
    <div className="relative shrink-0">
      <button
        type="button"
        aria-expanded={open}
        aria-label={tr("Token 与上下文用量")}
        title={summaryTitle}
        onClick={() => setOpen((v) => !v)}
        className={cn(
          "inline-flex h-[23px] items-center gap-1 rounded-md border border-line bg-panel2 px-1.5 font-mono text-[10px] transition-colors outline-none hover:border-accent/35 hover:text-tx",
          open ? "border-accent/45 text-tx" : toneText
        )}
      >
        {hasCtx ? <ContextRing pct={ctxPct} tone={toneRing} /> : <Gauge size={11} strokeWidth={1.7} className="shrink-0 text-accent" />}
        <span>{hasCtx ? `${ctxPct >= 10 ? Math.round(ctxPct) : ctxPct.toFixed(1)}%` : fmtTokens(total)}</span>
        {hasCtx && total > 0 && (
          <span className="hidden text-tx3 min-[680px]:inline">· {fmtTokens(total)}</span>
        )}
      </button>

      {open && (
        <>
          <button
            type="button"
            aria-label={tr("关闭用量详情")}
            className="fixed inset-0 z-40 cursor-default"
            onClick={() => setOpen(false)}
          />
          <div
            role="dialog"
            aria-label={tr("Token 与上下文用量")}
            className="absolute bottom-[calc(100%+8px)] right-0 z-50 w-[min(260px,84vw)] rounded-lg border border-line-strong bg-elev p-2.5 shadow-xl"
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
              {usage.estimated_cost_usd != null && (
                <div className="flex justify-between text-tx3">
                  <span>{tr("估算费用")}</span>
                  <b className="font-mono text-tx">${usage.estimated_cost_usd.toFixed(4)}</b>
                </div>
              )}
            </div>

            <button
              type="button"
              onClick={() => {
                setOpen(false);
                openInspectorTab("usage", runId);
              }}
              className="mt-2 inline-flex h-[26px] w-full items-center justify-center gap-1 rounded-md border border-line bg-panel2 text-[10.5px] text-tx2 transition-colors outline-none hover:border-accent/40 hover:text-tx"
            >
              <span>{tr("展开完整用量面板")}</span>
              <ExternalLink size={11} strokeWidth={1.7} />
            </button>
          </div>
        </>
      )}
    </div>
  );
}

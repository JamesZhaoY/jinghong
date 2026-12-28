import { memo, useMemo, useState } from "react";
import { CheckCircle2, ChevronDown, ChevronRight, FileSearch, RotateCcw, XCircle } from "lucide-react";
import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { cn } from "@/components/ui/cn";
import { useEvents, type BatchCaseProgress } from "@/stores/events";
import { useDrafts } from "@/stores/drafts";
import { useUi } from "@/stores/ui";
import { toast } from "@/stores/toast";
import type { ToolStatus } from "@/lib/types";

export interface ParsedBatchResult {
  ok: boolean;
  partialOk: boolean;
  total: number;
  succeeded: number;
  failed: number;
  cases: BatchCaseProgress[];
  detailEvidenceId: string;
}

export function parseBatchToolResult(raw?: string): ParsedBatchResult | null {
  if (!raw || !raw.trim()) return null;
  try {
    const obj = JSON.parse(raw);
    if (!obj || typeof obj !== "object") return null;
    const total = Number(obj.total ?? 0);
    const succeeded = Number(obj.succeeded ?? 0);
    const failed = Number(obj.failed ?? (Number.isFinite(total) && Number.isFinite(succeeded) ? Math.max(0, total - succeeded) : 0));
    const cases: BatchCaseProgress[] = Array.isArray(obj.cases)
      ? obj.cases
          .filter((c: unknown): c is Record<string, unknown> => Boolean(c && typeof c === "object"))
          .map((c: Record<string, unknown>, i: number) => {
            const rawIdx = c.case ?? c.index;
            const parsedIdx = Number(rawIdx);
            return {
              index: Number.isFinite(parsedIdx) && parsedIdx > 0 ? parsedIdx : i + 1,
              ok: Boolean(c.ok),
              ...(c.proxy_ip ? { proxy_ip: String(c.proxy_ip) } : {}),
              ...(c.proxy_country ? { proxy_country: String(c.proxy_country) } : {}),
              ...(c.mail_status ? { mail_status: String(c.mail_status) } : {}),
              ...(typeof c.exit_code === "number" && Number.isFinite(c.exit_code) ? { exit_code: c.exit_code } : {}),
              ...(c.error ? { error: String(c.error) } : {}),
            };
          })
      : [];
    const detailEvidenceId = typeof obj.detail_evidence_id === "string" ? obj.detail_evidence_id.trim() : "";
    const hasMetrics = (Number.isFinite(total) && total > 0) || cases.length > 0 || Boolean(detailEvidenceId);
    if (!hasMetrics) return null;
    const resolvedTotal = Number.isFinite(total) && total > 0 ? total : cases.length;
    const resolvedSucceeded = Number.isFinite(succeeded) ? succeeded : cases.filter((c) => c.ok).length;
    const resolvedFailed = Number.isFinite(failed) ? failed : Math.max(0, resolvedTotal - resolvedSucceeded);
    const partialOk = Boolean(obj.partial_ok) || (resolvedSucceeded > 0 && resolvedFailed > 0);
    return {
      ok: Boolean(obj.ok) || (resolvedSucceeded > 0 && resolvedFailed === 0),
      partialOk,
      total: resolvedTotal,
      succeeded: resolvedSucceeded,
      failed: resolvedFailed,
      cases,
      detailEvidenceId,
    };
  } catch {
    // Fallback regex parsing when result_preview was truncated before closing JSON brace.
    const num = (key: string) => {
      const m = new RegExp(`"${key}"\\s*:\\s*(\\d+)`).exec(raw);
      return m ? Number(m[1]) : NaN;
    };
    const total = num("total");
    const succeeded = num("succeeded");
    const failed = num("failed");
    const evMatch = /"detail_evidence_id"\s*:\s*"([^"]+)"/.exec(raw);
    const detailEvidenceId = evMatch?.[1]?.trim() ?? "";
    if (!Number.isFinite(total) && !detailEvidenceId) return null;
    const resolvedTotal = Number.isFinite(total) ? total : 0;
    const resolvedSucceeded = Number.isFinite(succeeded) ? succeeded : 0;
    const resolvedFailed = Number.isFinite(failed) ? failed : Math.max(0, resolvedTotal - resolvedSucceeded);
    const partialOk = /"partial_ok"\s*:\s*true/.test(raw) || (resolvedSucceeded > 0 && resolvedFailed > 0);
    return {
      ok: resolvedSucceeded > 0 && resolvedFailed === 0,
      partialOk,
      total: resolvedTotal,
      succeeded: resolvedSucceeded,
      failed: resolvedFailed,
      cases: [],
      detailEvidenceId,
    };
  }
}

function formatProxy(c: BatchCaseProgress): string {
  const ip = (c.proxy_ip || "").trim();
  const country = (c.proxy_country || "").trim();
  if (ip && country) return `${ip} (${country})`;
  return ip || country || "—";
}

export const BatchResultCard = memo(function BatchResultCard({
  runId,
  callId,
  status,
  result,
  compact = false,
}: {
  runId: string;
  callId: string;
  status: ToolStatus;
  result?: string;
  compact?: boolean;
}) {
  useLocale();
  const live = useEvents((s) => (runId && callId ? s.byRun[runId]?.batchProgress?.[callId] : undefined));
  const [expanded, setExpanded] = useState(false);

  const parsed = useMemo(() => parseBatchToolResult(result), [result]);
  const isRunning = status === "running" && !parsed;

  const total = parsed?.total || live?.total || 0;
  const succeeded = parsed ? parsed.succeeded : (live?.succeeded ?? 0);
  const failed = parsed ? parsed.failed : (live?.failed ?? 0);
  const completed = parsed ? Math.min(total || (succeeded + failed), succeeded + failed) : (live?.completed ?? (succeeded + failed));
  const cases = parsed?.cases.length ? parsed.cases : (live?.cases ?? []);
  const detailEvidenceId = parsed?.detailEvidenceId ?? "";
  const partialOk = !isRunning && (parsed?.partialOk ?? (succeeded > 0 && failed > 0));
  const allFailed = !isRunning && total > 0 && succeeded <= 0;

  if (!isRunning && !parsed && !live) return null;

  const okPct = total > 0 ? Math.min(100, (succeeded / total) * 100) : 0;
  const failPct = total > 0 ? Math.min(100 - okPct, (failed / total) * 100) : 0;

  const handleRetryFailed = () => {
    if (!runId || failed <= 0) return;
    const failedIndices = cases.filter((c) => !c.ok).map((c) => c.index);
    const prompt =
      failedIndices.length > 0
        ? tr("请仅重试上一次批量执行中失败的 {0} 个样本（样本编号：{1}），先排查失败原因后再重新验证。", failed, failedIndices.map((n) => `#${n}`).join(", "))
        : tr("请仅重试上一次批量执行中失败的 {0} 个样本，先排查失败原因后再重新验证。", failed);
    const drafts = useDrafts.getState();
    const existing = (drafts.composerText[runId] ?? "").trim();
    const nextText = existing && existing !== prompt ? `${existing}\n\n${prompt}` : prompt;
    drafts.setComposerText(runId, nextText);
    toast(tr("已填入失败样本重试指令"));
    if (typeof document !== "undefined") {
      const safeId = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(runId) : runId.replace(/"/g, '\\"');
      const scoped = document.querySelector<HTMLTextAreaElement>(`textarea[data-composer-run="${safeId}"]`);
      const input = scoped ?? document.querySelector<HTMLTextAreaElement>("textarea[data-composer]");
      input?.focus();
    }
  };

  return (
    <div
      data-batch-result-card={callId}
      className={cn(
        "mt-1 overflow-hidden rounded-lg border text-[11px]",
        isRunning
          ? "border-accent/30 bg-accent/[0.04]"
          : allFailed
            ? "border-danger/30 bg-danger/[0.04]"
            : partialOk
              ? "border-amber/35 bg-amber/[0.05]"
              : "border-teal/30 bg-teal/[0.04]",
        compact ? "p-2" : "px-2.5 py-2",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <span
            className={cn(
              "h-1.5 w-1.5 shrink-0 rounded-full",
              isRunning
                ? "animate-[breath_1.8s_ease-in-out_infinite] bg-accent"
                : allFailed
                  ? "bg-danger"
                  : partialOk
                    ? "bg-amber"
                    : "bg-teal",
            )}
          />
          <span className="font-medium text-tx">
            {isRunning
              ? tr("批量执行进行中")
              : allFailed
                ? tr("批量执行全部失败")
                : partialOk
                  ? tr("批量执行部分成功")
                  : tr("批量执行全部成功")}
          </span>
        </div>
        <span className="shrink-0 font-mono text-[10px] tabular-nums text-tx2">
          {isRunning
            ? tr("{0}/{1} · {2} 成功 / {3} 失败", completed, total || "?", succeeded, failed)
            : failed > 0
              ? tr("{0}/{1} 成功 · {2} 失败", succeeded, total, failed)
              : tr("{0}/{1} 成功", succeeded, total)}
        </span>
      </div>

      {total > 0 && (
        <div
          role="progressbar"
          aria-label={tr("批量样本执行进度")}
          aria-valuemin={0}
          aria-valuemax={total}
          aria-valuenow={completed}
          className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-line"
        >
          {okPct > 0 && <div className="h-full bg-teal transition-[width] duration-300" style={{ width: `${okPct}%` }} />}
          {failPct > 0 && <div className="h-full bg-danger transition-[width] duration-300" style={{ width: `${failPct}%` }} />}
        </div>
      )}

      {isRunning && live?.latestCase && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 truncate font-mono text-[10px] text-tx3">
          <span>{tr("最新样本")} #{live.latestCase.index}</span>
          <span className={live.latestCase.ok ? "text-teal" : "text-danger"}>
            {live.latestCase.ok ? tr("成功") : tr("失败")}
          </span>
          {(live.latestCase.proxy_ip || live.latestCase.proxy_country) && (
            <span>{formatProxy(live.latestCase)}</span>
          )}
          {live.latestCase.error && (
            <span className="min-w-0 truncate text-danger" title={live.latestCase.error}>
              {live.latestCase.error}
            </span>
          )}
        </div>
      )}

      <div className="mt-2 flex flex-wrap items-center gap-1.5">
        {cases.length > 0 && (
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => setExpanded((v) => !v)}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-panel px-2 text-[10px] text-tx2 transition-colors hover:border-accent/40 hover:text-tx"
          >
            {expanded ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
            <span>{expanded ? tr("收起逐样本明细") : tr("展开逐样本明细 ({0})", cases.length)}</span>
          </button>
        )}
        {detailEvidenceId && runId && (
          <button
            type="button"
            onClick={() => useUi.getState().openEvidence(runId, detailEvidenceId)}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-accent/35 bg-accent/10 px-2 text-[10px] font-medium text-accent transition-colors hover:bg-accent/18"
          >
            <FileSearch size={11} />
            <span>{tr("查看逐样本日志")}</span>
          </button>
        )}
        {!isRunning && failed > 0 && runId && (
          <button
            type="button"
            onClick={handleRetryFailed}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-amber/40 bg-amber/12 px-2 text-[10px] font-medium text-amber transition-colors hover:bg-amber/20"
          >
            <RotateCcw size={11} />
            <span>{tr("仅重试失败样本 ({0})", failed)}</span>
          </button>
        )}
      </div>

      {expanded && cases.length > 0 && (
        <div className="mt-2 overflow-x-auto rounded-md border border-line bg-bg/70">
          <table className="w-full min-w-[420px] border-collapse text-left text-[10px]">
            <thead>
              <tr className="whitespace-nowrap border-b border-line bg-panel2/70 text-tx3">
                <th className="px-2 py-1 font-medium">#</th>
                <th className="px-2 py-1 font-medium">{tr("状态")}</th>
                <th className="px-2 py-1 font-medium">{tr("代理出口")}</th>
                <th className="px-2 py-1 font-medium">{tr("邮箱状态")}</th>
                <th className="px-2 py-1 font-medium">{tr("退出码")}</th>
                <th className="px-2 py-1 font-medium">{tr("错误摘要")}</th>
              </tr>
            </thead>
            <tbody>
              {cases.map((c) => (
                <tr key={c.index} className="border-b border-line/60 last:border-0 hover:bg-accent/5">
                  <td className="px-2 py-1 font-mono text-tx3">#{c.index}</td>
                  <td className="px-2 py-1">
                    {c.ok ? (
                      <span className="inline-flex items-center gap-0.5 text-teal">
                        <CheckCircle2 size={11} aria-hidden="true" />
                        {tr("成功")}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-0.5 text-danger">
                        <XCircle size={11} aria-hidden="true" />
                        {tr("失败")}
                      </span>
                    )}
                  </td>
                  <td className="px-2 py-1 font-mono text-tx2">{formatProxy(c)}</td>
                  <td className="px-2 py-1 font-mono text-tx2">{c.mail_status || "—"}</td>
                  <td className="px-2 py-1 font-mono text-tx3">{c.exit_code !== undefined ? c.exit_code : "—"}</td>
                  <td className="max-w-[180px] truncate px-2 py-1 text-danger" title={c.error || ""}>
                    {c.error || "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
});

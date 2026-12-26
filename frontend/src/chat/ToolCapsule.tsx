import { memo } from "react";
import { tr } from "@/i18n";
import { cn } from "@/components/ui/cn";
import { useUi } from "@/stores/ui";
import type { ToolCall } from "@/lib/types";
import { describeTool, fmtMs, summarizeResult, toolMeta } from "./toolMeta";
import type { RawToolEvent } from "./toolJournal";
import { BatchResultCard } from "./BatchResultCard";

const LIMIT = 8;

export const ToolCapsule = memo(function ToolCapsule({
  ev,
  onFocus,
}: {
  ev: RawToolEvent;
  onFocus: (callId: string) => void;
}) {
  const meta = toolMeta(ev.name);
  const target = describeTool(ev.name, ev.args);
  const summary = ev.resultPreview ? summarizeResult(ev.name, ev.resultPreview, ev.callId) : null;
  const isPartial = Boolean(summary?.partial);
  const tone =
    ev.status === "running"
      ? "run"
      : isPartial
        ? "warn"
        : ev.status === "fail"
          ? "fail"
          : ev.status === "skipped"
            ? "skip"
            : "ok";

  return (
    <button
      type="button"
      onClick={() => onFocus(ev.callId)}
      title={`${meta.label}${target ? ` · ${target}` : ""}${ev.durationMs ? ` · ${fmtMs(ev.durationMs)}` : ""}`}
      className={cn(
        "inline-flex h-[26px] max-w-full items-center gap-1.5 rounded-md border border-line bg-accent/4 px-2 text-[10.5px] text-tx2 transition-colors hover:border-accent/35 hover:text-tx",
        ev.status === "running" && "relative overflow-hidden border-accent/30",
        isPartial && "border-amber/35 bg-amber/8"
      )}
    >
      {ev.status === "running" && (
        <span
          aria-hidden
          className="pointer-events-none absolute inset-0 animate-[beam_1.6s_linear_infinite] bg-[linear-gradient(90deg,transparent,rgba(126,139,240,.16),transparent)]"
        />
      )}
      <span
        className={cn(
          "grid h-4 w-4 flex-none place-items-center rounded font-mono text-[9px]",
          tone === "ok" && "bg-teal/12 text-teal",
          tone === "run" && "bg-accent/13 text-accent",
          tone === "warn" && "bg-amber/15 text-amber",
          tone === "fail" && "bg-danger/12 text-danger",
          tone === "skip" && "bg-tx3/12 text-tx3"
        )}
      >
        {meta.glyph}
      </span>
      <span className="truncate">{meta.label || ev.name}</span>
      {ev.durationMs > 0 && <span className="flex-none text-tx3">{fmtMs(ev.durationMs)}</span>}
    </button>
  );
});

export function ToolCapsules({
  list,
  onFocus,
}: {
  list: RawToolEvent[];
  onFocus: (callId: string) => void;
}) {
  if (!list.length) return null;
  const shown = list.length > LIMIT ? list.slice(-LIMIT) : list;
  const hidden = list.length - shown.length;
  return (
    <div className="my-2.5 flex flex-wrap gap-1.5">
      {hidden > 0 && (
        <span className="inline-flex h-[26px] items-center px-1.5 text-[10.5px] text-tx3">
          ＋{tr("{0} 次较早调用", hidden)}
        </span>
      )}
      {shown.map((ev) => (
        <ToolCapsule key={ev.callId || `${ev.name}-${ev.ts}`} ev={ev} onFocus={onFocus} />
      ))}
      {list.length > LIMIT && (
        <span className="inline-flex h-[26px] items-center px-1.5 text-[10.5px] text-tx3">{tr("明细见右侧检查器")}</span>
      )}
    </div>
  );
}

export const InlineToolList = memo(function InlineToolList({
  tools,
  runId,
}: {
  tools: ToolCall[];
  runId: string;
}) {
  if (!tools.length) return null;
  const focus = (callId: string) => useUi.getState().focusToolCall(runId, callId);

  return (
    <div className="my-1.5 flex flex-col gap-1">
      {tools.map((call, idx) => {
        const meta = toolMeta(call.name);
        const target = describeTool(call.name, call.args);
        const durationMs =
          call.durationMs ??
          (call.startedAt && call.endedAt ? Math.max(0, (call.endedAt - call.startedAt) * 1000) : 0);
        const summary = call.result ? summarizeResult(call.name, call.result, call.callId) : null;
        const isPartial = Boolean(summary?.partial);
        const statusBadge =
          call.status === "running"
            ? { text: tr("执行中"), cls: "text-accent" }
            : call.status === "skipped"
              ? { text: tr("已跳过"), cls: "text-amber" }
              : isPartial && summary
                ? { text: summary.text, cls: "text-amber" }
                : call.status === "fail"
                  ? { text: summary && !summary.ok ? summary.text : tr("失败"), cls: "text-danger" }
                  : summary && summary.text !== tr("完成")
                    ? { text: summary.text, cls: "text-teal" }
                    : null;

        return (
          <div key={call.callId || `${call.name}-${idx}`} className="min-w-0">
            <button
              type="button"
              onClick={() => focus(call.callId)}
              title={`${meta.label}${target ? ` · ${target}` : ""}${durationMs ? ` · ${fmtMs(durationMs)}` : ""}`}
              className={cn(
                "group relative flex w-full min-w-0 items-center gap-2 overflow-hidden rounded-md border px-2 py-1 text-left text-[11px] transition-colors",
                call.status === "running"
                  ? "border-accent/30 bg-accent/6 text-tx"
                  : isPartial
                    ? "border-amber/35 bg-amber/6 text-tx2 hover:border-amber/55 hover:text-tx"
                    : call.status === "fail"
                      ? "border-danger/25 bg-danger/5 text-tx2 hover:border-danger/45 hover:text-tx"
                      : "border-line bg-panel/70 text-tx2 hover:border-accent/35 hover:bg-accent/5 hover:text-tx"
              )}
            >
              {call.status === "running" && (
                <span
                  aria-hidden
                  className="pointer-events-none absolute inset-0 -translate-x-full animate-[beam_1.8s_linear_infinite] bg-[linear-gradient(90deg,transparent,rgba(126,139,240,.14),transparent)]"
                />
              )}
              <span
                className={cn(
                  "grid h-4 w-4 shrink-0 place-items-center rounded font-mono text-[9px]",
                  isPartial
                    ? "bg-amber/15 text-amber"
                    : call.status === "ok"
                      ? "bg-teal/12 text-teal"
                      : call.status === "running"
                        ? "bg-accent/15 text-accent"
                        : call.status === "fail"
                          ? "bg-danger/12 text-danger"
                          : "bg-amber/12 text-amber"
                )}
              >
                {meta.glyph}
              </span>
              <span className="shrink-0 font-medium text-tx/90">{meta.label}</span>
              {target && (
                <span className="min-w-0 flex-1 truncate font-mono text-[10px] text-tx3 group-hover:text-tx2">
                  {target}
                </span>
              )}
              {!target && <span className="flex-1" />}
              {statusBadge && (
                <span className={cn("max-w-[160px] shrink-0 truncate font-mono text-[9.5px]", statusBadge.cls)}>
                  {statusBadge.text}
                </span>
              )}
              {durationMs > 0 && (
                <span className="shrink-0 font-mono text-[9.5px] tabular-nums text-tx3">
                  {fmtMs(durationMs)}
                </span>
              )}
            </button>
            {call.name === "workflow_run_batch" && (
              <BatchResultCard
                runId={runId}
                callId={call.callId}
                status={call.status}
                result={call.result}
              />
            )}
          </div>
        );
      })}
    </div>
  );
});

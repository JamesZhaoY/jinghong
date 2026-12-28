import { memo } from "react";
import { tr } from "@/i18n";
import { useDraggable } from "@dnd-kit/core";
import type { RunMeta } from "@/lib/types";
import { fmtRelative } from "@/lib/format";
import { cn } from "@/components/ui/cn";
import { useEvents } from "@/stores/events";

const DOT: Record<string, string> = {
  running: "bg-[var(--jh-brand)] jh-pulse-dot",
  waiting_for_human: "bg-[var(--jh-amber)] jh-pulse-dot",
  completed: "bg-[var(--jh-emerald)]",
  validation_failed: "bg-[var(--jh-amber)]",
  stopped: "bg-[var(--jh-tx-3)]",
  error: "bg-[var(--jh-rose)]",
  idle: "bg-[var(--jh-tx-3)]",
};

const LABEL: Record<string, string> = {
  get running() { return tr("运行中"); },
  get waiting_for_human() { return tr("等待人工"); },
  get completed() { return tr("已完成"); },
  get validation_failed() { return tr("待核验"); },
  get stopped() { return tr("已停止"); },
  get error() { return tr("执行中断"); },
  get idle() { return tr("待命"); },
};

export const RunItem = memo(function RunItem({
  run,
  active,
  onSelect,
  onContextMenu,
}: {
  run: RunMeta;
  active: boolean;
  onSelect: (runId: string) => void;
  onContextMenu: (run: RunMeta, e: React.MouseEvent) => void;
}) {
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({
    id: `run:${run.id}`,
    data: { runId: run.id },
  });

  const pinned = Boolean(run.is_pinned);
  const liveStatus = useEvents((state) => state.byRun[run.id]?.status);
  const status = String(liveStatus && liveStatus !== "idle" ? liveStatus : run.status ?? "idle");

  return (
    <div
      ref={setNodeRef}
      {...attributes}
      {...listeners}
      role="button"
      tabIndex={0}
      aria-current={active ? "true" : undefined}
      onClick={() => onSelect(run.id)}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect(run.id);
        }
      }}
      onContextMenu={(e) => {
        e.preventDefault();
        onContextMenu(run, e);
      }}
      className={cn(
        "relative flex cursor-pointer items-start gap-2 rounded-[8px] px-2.5 py-2 transition-all duration-150",
        active
          ? "bg-[var(--jh-elevated)] text-[var(--jh-tx-1)] shadow-[inset_0_0_0_1px_var(--jh-line-strong),var(--jh-sheen)]"
          : "text-[var(--jh-tx-2)] hover:bg-[var(--jh-hover)]/75 hover:text-[var(--jh-tx-1)]",
        isDragging && "opacity-50"
      )}
    >
      {active && <span className="absolute bottom-2 left-0 top-2 w-[2px] rounded-r bg-[var(--jh-brand)]" />}
      <span className={cn("mt-1.5 h-1.5 w-1.5 flex-none rounded-full", DOT[status] ?? "bg-[var(--jh-tx-3)]")} />
      <span className="min-w-0 flex-1">
        <span className={cn("block truncate text-[12.5px] font-medium leading-snug", active ? "text-[var(--jh-tx-1)]" : "text-[var(--jh-tx-2)]")}>
          {run.title || tr("未命名任务")}
        </span>
        <span className="mt-1 flex items-center gap-1.5 text-[10.5px] text-[var(--jh-tx-3)]">
          <span>{LABEL[status] ?? status}</span>
          <span>·</span>
          <span>{fmtRelative(Number(run.updated_at ?? run.created_at ?? 0))}</span>
          {pinned && <span className="text-[var(--jh-brand)]">{tr("置顶")}</span>}
        </span>
      </span>
    </div>
  );
});

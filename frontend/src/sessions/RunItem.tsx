import { memo } from "react";
import { tr } from "@/i18n";
import { useDraggable } from "@dnd-kit/core";
import type { RunMeta } from "@/lib/types";
import { fmtRelative } from "@/lib/format";
import { cn } from "@/components/ui/cn";
import { useEvents } from "@/stores/events";

const DOT: Record<string, string> = {
  running: "bg-accent shadow-[0_0_0_3px_rgba(126,139,240,.15)]",
  waiting_for_human: "bg-amber shadow-[0_0_0_3px_rgba(227,165,74,.15)]",
  completed: "bg-teal",
  validation_failed: "bg-amber",
  stopped: "bg-tx3",
  error: "bg-danger",
  idle: "bg-tx3",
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
        "flex cursor-pointer items-start gap-2 rounded-[7px] px-2 py-1.5 transition-colors",
        active ? "bg-accent/13" : "hover:bg-accent/8",
        isDragging && "opacity-50"
      )}
    >
      <span className={cn("mt-1.5 h-[5px] w-[5px] flex-none rounded-full", DOT[status] ?? "bg-tx3")} />
      <span className="min-w-0 flex-1">
        <span className={cn("block truncate text-[12px]", active ? "text-tx" : "text-tx2")}>
          {run.title || tr("未命名任务")}
        </span>
        <span className="mt-px flex items-center gap-1.5 text-[10px] text-tx3">
          <span>{LABEL[status] ?? status}</span>
          <span>·</span>
          <span>{fmtRelative(Number(run.updated_at ?? run.created_at ?? 0))}</span>
          {pinned && <span className="text-accent/70">{tr("置顶")}</span>}
        </span>
      </span>
    </div>
  );
});

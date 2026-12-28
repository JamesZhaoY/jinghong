import { memo } from "react";
import { tr } from "@/i18n";
import { useDroppable } from "@dnd-kit/core";
import { ChevronRight, Folder, FolderOpen, FolderPlus, Plus } from "lucide-react";
import type { Folder as FolderType, RunMeta } from "@/lib/types";
import { cn } from "@/components/ui/cn";
import { RunItem } from "./RunItem";

export const FolderGroup = memo(function FolderGroup({
  folderKey,
  folder,
  runs,
  collapsed,
  onToggle,
  activeRunId,
  highlighted,
  onCreateTask,
  onSelect,
  onRunContext,
  onFolderContext,
}: {
  folderKey: string;
  folder: FolderType | null;
  runs: RunMeta[];
  collapsed: boolean;
  onToggle: (folderKey: string) => void;
  activeRunId: string;
  highlighted: boolean;
  onCreateTask?: (folderId: string) => void;
  onSelect: (runId: string) => void;
  onRunContext: (run: RunMeta, e: React.MouseEvent) => void;
  onFolderContext?: (folder: FolderType, e: React.MouseEvent) => void;
}) {
  const { setNodeRef, isOver } = useDroppable({
    id: `folder:${folder?.id ?? "__none"}`,
    data: { folderId: folder?.id ?? "" },
  });
  const FolderIcon = folder ? (collapsed ? Folder : FolderOpen) : FolderPlus;

  return (
    <div className="mt-1.5">
      <div
        ref={setNodeRef}
        className={cn(
          "group/folder flex min-h-8 items-center gap-1 rounded-[7px] px-1.5 transition-colors",
          highlighted ? "bg-[var(--jh-brand-soft)]" : "hover:bg-[var(--jh-hover)]/60",
          isOver && "bg-[var(--jh-brand-soft)] outline outline-1 -outline-offset-1 outline-[var(--jh-brand-line)]"
        )}
        onContextMenu={(e) => {
          if (!folder) return;
          e.preventDefault();
          onFolderContext?.(folder, e);
        }}
      >
        <button
          type="button"
          onClick={() => onToggle(folderKey)}
          aria-expanded={!collapsed}
          className="flex min-w-0 flex-1 items-center gap-1.5 py-1 text-left"
        >
          <ChevronRight
            size={12}
            strokeWidth={1.7}
            className={cn("flex-none text-[var(--jh-tx-3)] transition-transform", !collapsed && "rotate-90")}
          />
          <FolderIcon size={13} strokeWidth={1.7} className={cn("flex-none", highlighted || isOver ? "text-[var(--jh-brand)]" : "text-[var(--jh-tx-3)]")} />
          <span title={folder?.name} className={cn("truncate text-[11px] font-medium", highlighted ? "text-[var(--jh-tx-1)]" : "text-[var(--jh-tx-2)]")}>
            {folder?.name ?? tr("未分组")}
          </span>
          {onCreateTask && (
            <span className="ml-auto hidden pr-0.5 font-mono text-[10px] tabular-nums text-[var(--jh-tx-3)] pointer-coarse:inline">
              {runs.length}
            </span>
          )}
        </button>
        <div className="relative flex size-7 flex-none items-center justify-center">
          <span
            className={cn(
              "font-mono text-[10px] tabular-nums text-[var(--jh-tx-3)] transition-opacity",
              onCreateTask && "pointer-coarse:hidden pointer-fine:group-hover/folder:opacity-0 pointer-fine:group-focus-within/folder:opacity-0"
            )}
          >
            {runs.length}
          </span>
          {onCreateTask && (
            <button
              type="button"
              onClick={() => onCreateTask(folder?.id ?? "")}
              aria-label={tr("新建任务（{0}）", folder?.name ?? tr("未分组"))}
              title={tr("新建任务")}
              className="absolute inset-0 grid place-items-center rounded-[6px] text-[var(--jh-tx-3)] transition-opacity hover:bg-[var(--jh-subtle)] hover:text-[var(--jh-brand)] focus-visible:opacity-100 pointer-fine:opacity-0 pointer-fine:group-hover/folder:opacity-100 pointer-fine:group-focus-within/folder:opacity-100"
            >
              <Plus size={13} strokeWidth={1.7} />
            </button>
          )}
        </div>
      </div>
      {!collapsed && (
        <div className={cn("mt-0.5 ml-3 flex flex-col gap-0.5 border-l pl-2", highlighted ? "border-[var(--jh-brand-line)]" : "border-[var(--jh-line)]")}>
          {runs.map((run) => (
            <RunItem
              key={run.id}
              run={run}
              active={run.id === activeRunId}
              onSelect={onSelect}
              onContextMenu={onRunContext}
            />
          ))}
          {!runs.length && <p className="px-2 py-1 text-[10px] text-[var(--jh-tx-3)]">{tr("拖拽会话到此处归类")}</p>}
        </div>
      )}
    </div>
  );
});

export function NewFolderButton({ onCreate }: { onCreate: () => void }) {
  return (
    <button
      type="button"
      onClick={onCreate}
      aria-label={tr("新建目录")}
      title={tr("新建目录")}
      className="grid h-[26px] w-[26px] place-items-center rounded-md text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
    >
      <Plus size={14} strokeWidth={1.7} />
    </button>
  );
}

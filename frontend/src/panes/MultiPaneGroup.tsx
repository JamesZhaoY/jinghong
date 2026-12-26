import { Fragment, type ReactNode } from "react";
import { Panel, PanelGroup, PanelResizeHandle } from "react-resizable-panels";
import { X } from "lucide-react";
import { tr } from "@/i18n";

export interface PaneEntry {
  id: string;
  runId: string;
}

export function MultiPaneGroup({
  items,
  onClosePane,
  children,
}: {
  items: PaneEntry[];
  onClosePane: (id: string) => void;
  children: (runId: string, id: string) => ReactNode;
}) {
  const total = items.length;
  const minimum = Math.min(22, 80 / Math.max(1, total));
  return (
    <div className="min-h-0 flex-1 overflow-x-auto">
      <PanelGroup direction="horizontal" style={{ minWidth: total * 320 }}>
        {items.map(({ id, runId }, index) => (
          <Fragment key={id}>
            {index > 0 && (
              <PanelResizeHandle className="w-[3px] bg-line transition-colors hover:bg-accent/40 data-[resize-handle-state=drag]:bg-accent/60" />
            )}
            <Panel id={id} order={index} minSize={minimum} className="flex min-h-0 min-w-0 flex-col">
              <PaneHeader
                title={index ? tr("分窗 {0} / {1}", index + 1, total) : tr("主窗")}
                runId={runId}
                onClose={index ? () => onClosePane(id) : undefined}
              />
              {children(runId, id)}
            </Panel>
          </Fragment>
        ))}
      </PanelGroup>
    </div>
  );
}

function PaneHeader({
  title,
  runId,
  onClose,
}: {
  title: string;
  runId: string;
  onClose?: () => void;
}) {
  return (
    <header className="flex h-8 flex-none items-center gap-2 border-b border-line bg-panel2/60 px-2.5">
      <span className="text-[10.5px] font-medium text-tx2">{title}</span>
      <span className="min-w-0 flex-1 truncate font-mono text-[9.5px] text-tx3">{runId || tr("新任务")}</span>
      {onClose && (
        <button
          type="button"
          aria-label={tr("关闭{0}", title)}
          title={tr("关闭{0}", title)}
          onClick={onClose}
          className="grid h-5 w-5 place-items-center rounded text-tx3 hover:bg-danger/12 hover:text-danger"
        >
          <X size={12} strokeWidth={2} />
        </button>
      )}
    </header>
  );
}

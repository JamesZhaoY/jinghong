import { Suspense, type ReactNode } from "react";
import { lazyRetry } from "@/lib/lazyRetry";
import { useUi } from "@/stores/ui";
import { useMediaQuery } from "@/shell/useHotkeys";

const MultiPaneGroup = lazyRetry(() =>
  import("./MultiPaneGroup").then((m) => ({ default: m.MultiPaneGroup }))
);

export function PaneGrid({ children }: { children: (runId: string, id: string) => ReactNode }) {
  const activeRunId = useUi((s) => s.activeRunId);
  const panes = useUi((s) => s.panes);
  const closePane = useUi((s) => s.closePane);
  const narrow = useMediaQuery("(max-width: 980px)");
  const visible = narrow ? [] : panes;
  const total = visible.length + 1;

  if (total === 1) {
    return (
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {children(activeRunId, "main")}
      </div>
    );
  }

  return (
    <Suspense
      fallback={
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          {children(activeRunId, "main")}
        </div>
      }
    >
      <MultiPaneGroup
        items={[{ id: "main", runId: activeRunId }, ...visible]}
        onClosePane={closePane}
      >
        {children}
      </MultiPaneGroup>
    </Suspense>
  );
}

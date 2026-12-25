import { useEffect, useState } from "react";
import { tr } from "@/i18n";
import { fmtDuration } from "@/lib/format";
import { useEvents } from "@/stores/events";
import { useRuns } from "@/stores/runs";

export function RunElapsed({ runId }: { runId: string }) {
  const sliceStatus = useEvents((s) => s.byRun[runId]?.status);
  const sliceStartedAt = useEvents((s) => s.byRun[runId]?.startedAt ?? 0);
  const sliceEndedAt = useEvents((s) => s.byRun[runId]?.endedAt ?? 0);
  const run = useRuns((state) => state.runs.find((item) => item.id === runId));
  const status = sliceStatus ?? run?.status;
  const running = status === "running" || status === "waiting_for_human";
  const startedAt = sliceStartedAt || run?.created_at;
  const [now, setNow] = useState(() => Date.now() / 1000);

  useEffect(() => {
    if (!running || !startedAt) return;
    const tick = () => {
      if (!document.hidden) setNow(Date.now() / 1000);
    };
    const sync = () => {
      if (!document.hidden) setNow(Date.now() / 1000);
    };
    setNow(Date.now() / 1000);
    const timer = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", sync);
    };
  }, [runId, running, startedAt]);

  const endedAt = running ? now : sliceEndedAt || run?.updated_at;
  return (
    <span className="font-mono tabular-nums" title={tr("运行耗时")}>
      {startedAt && endedAt ? fmtDuration(endedAt - startedAt) : "—"}
    </span>
  );
}

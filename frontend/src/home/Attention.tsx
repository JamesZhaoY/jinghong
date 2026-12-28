import { useEffect, useState } from "react";
import { bilingual as t } from "@/i18n/locale";
import { get } from "@/lib/api";
import { useUi } from "@/stores/ui";

interface Entry { id: string; title: string; status: string }
interface Snapshot {
  alerts: Entry[];
  changes: { id: string; title: string; state: string }[];
  due_count: number;
}

export function Attention({ refreshed }: { refreshed: number }) {
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [failed, setFailed] = useState(false);
  const openRun = useUi((state) => state.openRun);
  const setView = useUi((state) => state.setView);
  useEffect(() => {
    const controller = new AbortController();
    let loading = false;
    async function update() {
      if (document.hidden || loading) return;
      loading = true;
      try {
        const next = await get<Snapshot>("/api/control-center", controller.signal);
        if (!controller.signal.aborted) {
          setSnapshot(next);
          setFailed(false);
        }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      } finally { loading = false; }
    }
    void update();
    const timer = window.setInterval(update, 30000);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", update);
      controller.abort();
    };
  }, [refreshed]);
  if (failed) return <p role="status" className="text-xs text-amber">{t("暂时无法刷新待办，请重试。", "Unable to refresh action items. Please retry.")}</p>;
  if (!snapshot) return null;
  const labels: Record<string, string> = {
    unverified: t("回归待核验", "Regression needs review"),
    authorization: t("待授权", "Permission required"), human: t("等待人工", "Needs input"),
    waiting_for_human: t("等待人工", "Needs input"), error: t("执行中断", "Interrupted"),
    validation_failed: t("待核验", "Review results"), changed: t("回归异常", "Regression"),
    unavailable: t("基线失效", "Baseline unavailable"), running: t("执行中", "Running"),
  };
  const items = [
    ...snapshot.alerts.filter((item) => item.status !== "running"),
    ...snapshot.changes.map((item) => ({ ...item, status: item.state })),
    ...snapshot.alerts.filter((item) => item.status === "running"),
  ];
  if (!items.length && !snapshot.due_count) return null;
  return <section className="jh-surface rounded-[11px] p-3.5">
    <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-xs font-medium">
      <h2 className="whitespace-nowrap">{t("任务动态", "Task activity")}</h2>
      {snapshot.due_count > 0 && <button className="whitespace-nowrap text-amber hover:underline" onClick={() => setView("docs")}>
        {t("文档待复核", "Documents due")} · {snapshot.due_count} →
      </button>}
    </div>
    <div className="grid max-h-36 gap-x-3 overflow-y-auto md:grid-cols-2">
      {items.map((item) => <button key={item.status + item.id} onClick={() => openRun(item.id)}
        className="flex min-w-0 items-center gap-2 rounded px-1 py-1.5 text-left text-[11px] hover:bg-panel2">
        <span className={item.status === "running" ? "text-accent" : "text-amber"}>{labels[item.status] ?? item.status}</span>
        <span className="min-w-0 flex-1 truncate text-tx2">{item.title || item.id}</span>
      </button>)}
    </div>
  </section>;
}

import { useEffect, useState } from "react";
import { TimerReset } from "lucide-react";
import { get, put } from "@/lib/api";
import { bilingual as t } from "@/i18n/locale";
import { Button, Select } from "@/components/ui/primitives";
import { fmtRelative } from "@/lib/format";

interface Monitor {
  baseline_id: string;
  minutes: number;
  checked_at?: number;
  state?: string;
  issues?: string[];
}

export function RegressionSettings({runId}: {runId: string}) {
  const path = "/api/agent/runs/" + encodeURIComponent(runId) + "/regression";
  const [monitor,setMonitor] = useState<Monitor>();
  const [choices,setChoices] = useState<{label:string;value:string}[]>([]);
  const [message,setMessage] = useState("");
  const [busy,setBusy] = useState(false);
  const [open,setOpen] = useState(false);
  const states: Record<string,string> = {
    unverified: t("缺少已通过的验收结果", "Missing successful validation"),
    stable: t("未发现退化", "No regressions"), changed:t("存在退化", "Regression detected"),
    waiting:t("等待新执行结果", "Waiting for a new execution"), unavailable:t("基线不可用", "Baseline unavailable"),
  };
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setMonitor(undefined);
    setMessage("");
    void Promise.all([get<Monitor>(path,controller.signal),get<{items:{execution_id:string;title:string}[]}>("/api/executions/baselines",controller.signal)])
      .then(([current, baselines]) => {
        if (controller.signal.aborted) return;
        setMonitor(current);
        setChoices(baselines.items.map((item) => ({ value:item.execution_id,label:item.title + " · " + item.execution_id.slice(-8) })));
      }).catch((err) => { if (!controller.signal.aborted) setMessage(String(err)); });
    return () => controller.abort();
  }, [open,path]);
  const save = async () => {
    if (!monitor) return;
    setBusy(true);
    try {
      setMonitor(await put<Monitor>(path, {minutes:monitor.minutes,baseline_id:monitor.baseline_id}));
      setMessage(t("已保存", "Saved"));
    } catch (err) { setMessage(String(err)); } finally { setBusy(false); }
  };
  return <details className="rounded-lg border border-line px-3 py-2 text-[11px]" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer text-tx2"><TimerReset size={13} className="mr-1 inline" />{t("定时回归对比", "Scheduled regression comparison")}</summary>
    <p className="my-2 text-tx3">{t("定时对比本会话最新结束的执行与指定基线。仅检查本地指标，不重新执行外部操作。", "Compares the latest finished turn to a baseline. Uses local metrics only; no actions are replayed.")}</p>
    {monitor && <>
      <div className="flex flex-wrap items-center gap-2">
        <Select ariaLabel={t("检查间隔", "Check interval")} disabled={busy} value={String(monitor.minutes)}
          options={[0,15,60,360,1440].map((value) => ({value:String(value),label:value ? value + t(" 分钟", " min") : t("关闭", "Off")}))}
          onChange={(value) => { setMonitor({...monitor,minutes:Number(value)}); setMessage(""); }} />
        {monitor.minutes > 0 && <Select className="min-w-0 flex-1" ariaLabel={t("基线", "Baseline")} disabled={busy} value={monitor.baseline_id}
          placeholder={t("请选择已标记的基线", "Choose a pinned baseline")} options={choices}
          onChange={(baseline_id) => { setMonitor({...monitor,baseline_id}); setMessage(""); }} />}
        <Button size="sm" disabled={busy || (monitor.minutes>0 && !choices.some((item)=>item.value === monitor.baseline_id))} onClick={save}>{t("保存", "Save")}</Button>
      </div>
      {monitor.checked_at && <p className="mt-2 text-tx2">{fmtRelative(monitor.checked_at)} · {states[monitor.state || ""]} {monitor.issues?.join(" / ")}</p>}
    </>}
    {message && <p role="status" className="mt-1 text-tx3">{message}</p>}
  </details>;
}

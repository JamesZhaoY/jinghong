import { memo, useEffect, useRef, useState } from "react";
import { AlertCircle, Bookmark, ChevronRight, Download, FileText, GitBranch, History, Image, Pause, Play, RotateCw, X } from "lucide-react";
import { mentionedSites } from "@/home/siteMatch";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { Button, IconButton, Pill, Select } from "@/components/ui/primitives";
import { cn } from "@/components/ui/cn";
import { bilingual as t, useLocale } from "@/i18n/locale";
import { apiBlob, get, post, put } from "@/lib/api";
import { fmtDay, fmtTime } from "@/lib/format";
import { RuleEditor } from "@/projects/RuleEditor";
import { prepareTask, type ValidationRule } from "@/stores/taskOptions";
import { useEvents } from "@/stores/events";
import { useUi } from "@/stores/ui";
import { toast } from "@/stores/toast";
import { fmtMs, toolMeta } from "@/chat/toolMeta";
import { RegressionSettings } from "@/chat/RegressionSettings";
import { CompareFrames, Keyframe } from "./Keyframes";

type Summary = {
  tools: number; failures: number; duration_ms: number; passed: number; checks: number;
  validation: string; proposals: number; cause: string;
};
type Execution = {
  execution_id: string; run_id: string; status: string; started_at: number; ended_at: number | null;
  summary: Summary; baseline: number; parent_execution_id: string;
};
type Step = {
  seq: number; ts: number; kind: string; tool?: string; duration_ms?: number; ok?: boolean;
  status?: string; error_kind?: string; validation?: string; stop_code?: string; tool_call_id?: string;
};
type Check = { name: string; status?: string; evidence: string; passed: boolean; event_seq?: number };
type Detail = Execution & {
  timeline: Step[]; rules: ValidationRule[]; frames: number[]; checks: Check[]; reply: string; prompt: string; history_available: boolean;
  signoff?: { approved: number; reviewed_at: number } | null;
};
type Comparison = {
  metrics: { key: string; current: number; baseline: number; delta: number }[];
  regressions: string[]; validation: string; baseline_validation: string;
};
type Baseline = Pick<Execution, "execution_id" | "started_at"> & { title: string };
const root = "/api/executions/";
const detailPath = (id: string) => root + encodeURIComponent(id);
const timestamp = (value: number) => value ? fmtDay(value) + " " + fmtTime(value) : "—";

function label(key: string) {
  const labels: Record<string, string> = {
    duration_ms: t("耗时", "Duration"), tools: t("工具调用", "Tools"), failures: t("失败调用", "Failed calls"),
    passed: t("通过", "Passed"), checks: t("验收项", "Checks"), proposals: t("提案", "Proposals"),
    validation: t("验收", "Validation"), not_run: t("未验收", "Not checked"), manual: t("待人工确认", "Needs review"),
    unverified: t("证据不足", "Unverified"), failed: t("未通过", "Failed"), validation_failed: t("验收未通过", "Validation failed"),
    completed: t("执行结束", "Finished"), running: t("执行中", "Running"), stopped: t("已停止", "Stopped"),
    error: t("执行异常", "Error"), unknown: t("未知", "Unknown"), user_message: t("任务开始", "Started"),
    assistant_message: t("模型回复", "Model response"), task_checkpoint: t("检查点", "Checkpoint"),
    workflow_plan: t("更新计划", "Plan updated"), task_validation: t("验收报告", "Validation report"),
    task_completion: t("交付结果", "Delivery"), status_change: t("状态变化", "Status change"),
    waiting_for_human: t("等待人工操作", "Waiting for input"), human_resumed: t("人工恢复", "Resumed"),
    budget_exceeded: t("超出预算", "Budget exceeded"), reference_requested: t("请求授权", "Approval requested"),
    reference_decision: t("授权决定", "Approval decision"), reference_timeout: t("授权超时", "Approval timed out"),
    recovery_interrupted: t("运行中断", "Interrupted"), document_proposal_created: t("文档提案", "Document proposal"),
    source_proposal_created: t("源码提案", "Source proposal"), vault_proposal_created: t("凭据提案", "Vault proposal"),
    steer_applied: t("补充指令", "Instructions updated"), tool_end: t("工具结果", "Tool result"),
  };
  return labels[key] ?? key;
}

const stepTitle = (step: Step) => step.tool ? toolMeta(step.tool).label : label(step.kind);
function guidance(code: string) {
  if (/validation/.test(code)) return t("核对未通过的检查项，复算不改变原始结果。", "Review failed checks. Rechecking leaves original results unchanged.");
  if (/budget/.test(code)) return t("检查预算和已消耗用量，再决定是否继续。", "Review budget and usage before continuing.");
  if (/authoriz|human/.test(code)) return t("返回会话处理授权或人工确认。", "Return to chat for approval or input.");
  if (/model|llm|timeout|network/.test(code)) return t("检查模型诊断、网络与服务状态。", "Check model diagnostics, network and service status.");
  if (/tool/.test(code)) return t("在时间轴核对失败调用及前置步骤。", "Inspect failed calls and prerequisites on the timeline.");
  return t("核对最后一个检查点与诊断记录。", "Review the last checkpoint and diagnostics.");
}

function save(blob: Blob, name: string) {
  const anchor = document.createElement("a");
  anchor.href = URL.createObjectURL(blob);
  anchor.download = name;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(anchor.href), 5000);
}

function outline(item: Detail) {
  return item.timeline.filter((step) => ["tool_end", "task_checkpoint", "task_validation", "waiting_for_human", "error"].includes(step.kind))
    .map((step, index) => (index + 1) + ". " + stepTitle(step) + " · #" + step.seq +
      (step.ok === false ? " · " + label("failed") : step.ok ? " · " + t("成功", "OK") : ""));
}

function reportText(item: Detail) {
  return ["# jinghong · " + item.execution_id, "", timestamp(item.started_at), "",
    label(item.status) + " · " + label(item.summary.validation), "",
    item.signoff ? (item.signoff.approved ? t("人工已签收", "Accepted by reviewer") : t("人工已驳回", "Rejected by reviewer")) : "",
    ...item.checks.map(check => "    [" + (check.passed ? "x" : " ") + "] " + (check.name + " · " + check.evidence).replace(/[\n\r]+/g, " ")),
    "", "## " + t("时间轴", "Timeline"), "",
    ...item.timeline.map(step => "- #" + step.seq + " " + stepTitle(step) + (step.ok === false ? " · " + label("failed") : "")),
  ].join("\n");
}

function archive(item: Detail) {
  const site = mentionedSites(item.prompt)[0] || "";
  const title = [site, t("任务记录", "Task record"), timestamp(item.started_at)].filter(Boolean).join(" · ");
  const body = ["# " + title, item.reply, reportText(item)].filter(Boolean).join("\n\n");
  useUi.setState({ archiveDraft: { site, title, body_md: body, source_run_id: item.run_id } });
  useUi.getState().setView("docs");
}

async function downloadBundle(runId: string) {
  try {
    const { blob, headers } = await apiBlob("/api/agent/runs/" + encodeURIComponent(runId) + "/bundle");
    save(blob, runId + "-bundle.zip");
    if (headers.get("X-Archive-Truncated") === "1") toast(t("部分内容未打包，请查看归档内的告警清单。", "Some items were skipped. See archive warnings."), true);
  } catch (error) { toast(String(error), true); }
}

function CheckList({ checks }: { checks: Check[] }) {
  return <div className="divide-y divide-line">
    {checks.map((check, index) => <div key={index} className="flex items-start gap-2 py-2">
      <Pill tone={check.passed ? "ok" : check.status === "failed" ? "err" : "warn"}>{label(check.status || (check.passed ? "passed" : "failed"))}</Pill>
      <div className="min-w-0 flex-1 [overflow-wrap:anywhere]">
        <strong className="font-medium">{check.name}</strong>
        <p className="text-tx3">{check.event_seq ? "#" + check.event_seq + " · " : ""}{check.evidence}</p>
      </div>
    </div>)}
  </div>;
}

function Compare({ item }: { item: Detail }) {
  const [choices, setChoices] = useState<Baseline[]>([]);
  const [id, setId] = useState("");
  const [data, setData] = useState<{ baseline: Detail; diff: Comparison } | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    get<{ items: Baseline[] }>(root + "baselines", abort.signal).then(({ items }) => {
      const available = items.filter(row => row.execution_id !== item.execution_id);
      setChoices(available);
      setId(available[0]?.execution_id || "");
    }).catch(reason => { if (!abort.signal.aborted) setError(String(reason)); });
    return () => abort.abort();
  }, [item.execution_id]);
  useEffect(() => {
    if (!id) return;
    const abort = new AbortController();
    setError("");
    setData(null);
    Promise.all([get<Detail>(detailPath(id), abort.signal),
      get<Comparison>(detailPath(item.execution_id) + "/compare/" + encodeURIComponent(id), abort.signal)])
      .then(([baseline, diff]) => { if (!abort.signal.aborted) setData({ baseline, diff }); })
      .catch(reason => { if (!abort.signal.aborted) setError(String(reason)); });
    return () => abort.abort();
  }, [id, item.execution_id]);
  return <div className="space-y-3">
    {error && <p className="text-danger">{error}</p>}
    {!choices.length ? <p className="py-4 text-tx3">{t("请先在其他轮次或任务中设定基线。", "Set a baseline on another execution first.")}</p> :
      <Select value={id} onChange={setId} ariaLabel={t("选择基线", "Choose baseline")} options={choices.map(row => ({
        label: row.title + " · " + timestamp(row.started_at) + " · " + row.execution_id.slice(-6), value: row.execution_id,
      }))} />}
    {data && <>
      <div className="grid grid-cols-4 gap-y-2 rounded-lg border border-line bg-panel p-3 text-right tabular-nums">
        {[t("指标", "Metric"), t("当前", "Current"), t("基线", "Baseline"), t("变化", "Change")].map((name, index) => <div className={cn("text-tx3", index === 0 && "text-left")} key={name}>{name}</div>)}
        {data.diff.metrics.map(row => {
          const format = (value: number) => row.key === "duration_ms" ? fmtMs(value) : value;
          return <div className="contents" key={row.key}>
            <span className="text-left">{label(row.key)}</span><span>{format(row.current)}</span><span>{format(row.baseline)}</span>
            <span className={cn(data.diff.regressions.includes(row.key) && "text-danger")}>{row.delta > 0 ? "+" : row.delta < 0 ? "−" : ""}{format(Math.abs(row.delta))}</span>
          </div>;
        })}
        <span className="text-left">{label("validation")}</span><span>{label(data.diff.validation)}</span><span>{label(data.diff.baseline_validation)}</span>
        <span className="text-danger">{data.diff.regressions.includes("validation") ? t("退化", "Regression") : "—"}</span>
      </div>
      <CompareFrames key={id} current={item} baseline={data.baseline} />
    </>}
  </div>;
}

function Timeline({ item, selected, onSelect, setFrames, close }: {
  close: () => void;
  item: Detail; selected: number; onSelect: (index: number) => void; setFrames: (frames: number[]) => void;
}) {
  const [playing, setPlaying] = useState(false);
  const [issues, setIssues] = useState(false);
  const selectedRow = useRef<HTMLButtonElement>(null);
  const active = item.timeline[selected];
  const start = item.started_at;
  const steps = item.timeline.map((step, index) => ({ step, index })).filter(({ step }) =>
    !issues || step.ok === false || ["error", "reference_requested", "budget_exceeded", "waiting_for_human"].includes(step.kind)
    || ["manual", "failed", "unverified"].includes(step.validation ?? ""));
  useEffect(() => {
    if (!playing) return;
    const timer = window.setTimeout(() => {
      if (selected + 1 < item.timeline.length) onSelect(selected + 1);
      else setPlaying(false);
    }, 1100);
    return () => window.clearTimeout(timer);
  }, [playing, selected, onSelect, item.timeline.length]);
  useEffect(() => { if (playing) selectedRow.current?.scrollIntoView({ block: "nearest" }); }, [selected, playing]);
  return <div className="grid min-w-0 gap-3 md:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
    <div className="min-w-0">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Button size="sm" disabled={!active} onClick={() => {
          if (selected === item.timeline.length - 1) onSelect(0);
          setIssues(false);
          setPlaying(!playing);
        }}>{playing ? <Pause size={13} /> : <Play size={13} />}{playing ? t("暂停", "Pause") : t("播放记录", "Play timeline")}</Button>
        <Button size="sm" variant={issues ? "primary" : "ghost"} onClick={() => { setPlaying(false); setIssues(!issues); }}>{t("仅异常与干预", "Issues & input")}</Button>
        <span className="ml-auto text-tx3">{steps.length} / {item.timeline.length}</span>
      </div>
      <div className="max-h-[25dvh] space-y-0.5 overflow-y-auto rounded-lg border border-line p-1 md:max-h-[43dvh]">
        {!steps.length && <p className="p-2 text-tx3">{t("没有匹配的事件", "No matching events")}</p>}
        {steps.map(({ step, index }) => <button key={step.seq} ref={index === selected ? selectedRow : null}
          className={cn("flex w-full items-center gap-2 rounded-md px-2 py-2 text-left hover:bg-accent/10", index === selected && "bg-accent/15 text-accent")}
          onClick={() => { setPlaying(false); onSelect(index); }}>
          <span className="w-14 shrink-0 font-mono text-[10px] text-tx3">{step.ts && start ? fmtMs(Math.max(0, step.ts - start) * 1000) : "—"}</span>
          <span className={cn("min-w-0 flex-1 truncate", (step.ok === false || step.kind === "error") && "text-danger")}>{stepTitle(step)}</span>
          {item.frames.includes(step.seq) && <Image size={13} />}
          <span className="text-[10px] text-tx3">#{step.seq}</span>
        </button>)}
      </div>
    </div>
    {active && <div className="min-w-0 space-y-3 overflow-y-auto rounded-lg border border-line bg-panel/50 p-3 [overflow-wrap:anywhere] md:max-h-[48dvh]">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-accent">#{active.seq}</span><strong>{stepTitle(active)}</strong>
        {active.ok != null && <Pill tone={active.ok ? "ok" : "err"}>{active.ok ? t("成功", "Success") : label("failed")}</Pill>}
        {active.duration_ms != null && <span className="ml-auto text-tx3">{fmtMs(active.duration_ms)}</span>}
      </div>
      <p className="text-tx3">{[timestamp(active.ts), active.tool, active.status && label(active.status), active.error_kind, active.stop_code].filter(Boolean).join(" · ")}</p>
      {active.tool_call_id && <Button size="sm" onClick={() => {
        if (!active.tool_call_id) return;
        close();
        useUi.getState().focusToolCall(item.run_id, active.tool_call_id);
      }}>{t("定位工具调用", "Show tool call")}<ChevronRight size={13} /></Button>}
      {active.kind === "task_validation" && (active === item.timeline.filter(step => step.kind === "task_validation").at(-1)
        ? <CheckList checks={item.checks} /> : <Pill>{label(active.validation ?? "unknown")}</Pill>)}
      {active.kind === "user_message" && <p className="whitespace-pre-wrap">{item.prompt}</p>}
      {active.kind === "assistant_message" && active === item.timeline.filter(step => step.kind === "assistant_message").at(-1) && <p className="max-h-44 overflow-y-auto whitespace-pre-wrap">{item.reply}</p>}
      <Keyframe id={item.execution_id} seq={active.seq} frames={item.frames} onChange={setFrames} />
    </div>}
  </div>;
}

function Review({ id, close, onPin }: { id: string; close: () => void; onPin: (value: boolean) => void }) {
  const { confirm, confirmNode } = useConfirm();
  const [item, setItem] = useState<Detail | null>(null);
  const [tab, setTab] = useState("summary");
  const [advanced, setAdvanced] = useState(false);
  const [selected, setSelected] = useState(0);
  const [rules, setRules] = useState<ValidationRule[]>([]);
  const [through, setThrough] = useState(false);
  const [report, setReport] = useState<Check[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    get<Detail>(detailPath(id), abort.signal).then(data => {
      if (!abort.signal.aborted) {
        setItem(data);
        setRules(data.rules || []);
      }
    }).catch(reason => { if (!abort.signal.aborted) setError(String(reason)); });
    return () => abort.abort();
  }, [id]);
  if (!item) return <p className="py-4 text-tx3">{error || t("读取记录…", "Loading execution…")}</p>;
  const summary = item.summary;
  const step = item.timeline[selected];
  const sign = async (approved: boolean) => {
    if (!await confirm({ title: approved ? t("签收全部人工项？", "Accept all manual checks?") : t("驳回人工项？", "Reject manual checks?"),
      text: t("签收决定不可修改，不会覆盖原始验收结果。", "This decision is final and does not replace the recorded checks."),
      tone: approved ? "primary" : "danger" })) return;
    setBusy(true);
    try {
      const signoff = await post<Detail["signoff"]>(detailPath(id) + "/signoff", { approved });
      setItem(previous => previous && { ...previous, signoff });
    } catch (reason) { toast(String(reason), true); } finally { setBusy(false); }
  };
  const toggle = async () => {
    setBusy(true);
    try {
      await put(detailPath(id) + "/baseline", { enabled: !item.baseline });
      setItem(previous => previous && { ...previous, baseline: Number(!item.baseline) });
      onPin(!item.baseline);
    } catch (reason) { toast(String(reason), true); } finally { setBusy(false); }
  };
  const recheck = async () => {
    setBusy(true);
    setReport([]);
    try {
      const result = await post<{ checks: Check[] }>(detailPath(id) + "/recheck", { rules, through_seq: through ? step?.seq : undefined });
      setReport(result.checks);
    } catch (reason) { toast(String(reason), true); } finally { setBusy(false); }
  };
  const tabs = [
    ["summary", t("结果", "Result")], ["timeline", t("步骤回放", "Step replay")], ["validation", t("局部验收", "Recheck")],
    ["compare", t("对比", "Compare")], ["schedule", t("定时复核", "Schedule")],
  ];
  return <div className="space-y-3 text-[12px] leading-relaxed text-tx2">
    {confirmNode}
    <div className="flex flex-wrap items-center gap-1 border-b border-line pb-2">
      {tabs.slice(0, advanced ? tabs.length : 2).map(([key, title]) => <Button key={key} size="sm" variant={key === tab ? "primary" : "ghost"} onClick={() => setTab(key)}>{title}</Button>)}
      <Button size="sm" variant="ghost" className="ml-auto" aria-expanded={advanced} onClick={() => {
        if (advanced && tab !== "timeline") setTab("summary");
        setAdvanced(!advanced);
      }}>{advanced ? t("收起高级选项", "Hide advanced") : t("高级选项", "Advanced")}</Button>
      {advanced && <Button variant="ghost" size="sm" disabled={busy || !item.ended_at} onClick={() => void toggle()}>
        <Bookmark size={13} fill={item.baseline ? "currentColor" : "none"} />{item.baseline ? t("取消基线", "Unpin") : t("设为基线", "Set baseline")}
      </Button>}
    </div>
    {tab === "summary" && <>
      <div className="flex flex-wrap items-center gap-2 text-[11px] text-tx3 [overflow-wrap:anywhere]">
        <Pill>{label(item.status)}</Pill><span>{timestamp(item.started_at)}</span><span>{fmtMs(summary.duration_ms)}</span>
        {advanced && <span>{id}</span>}{item.parent_execution_id && <span>← {item.parent_execution_id}</span>}
      </div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {[[label("tools"), summary.tools], [label("failures"), summary.failures], [label("proposals"), summary.proposals],
          [label("validation"), summary.checks ? summary.passed + "/" + summary.checks : label(summary.validation)]].map(([key, value]) => <div className="rounded-lg border border-line bg-panel/60 px-3 py-2" key={key}>
          <div className="text-[11px] text-tx3">{key}</div><div className="mt-1 text-[16px] font-medium text-tx">{value}</div>
        </div>)}
      </div>
      {summary.cause && <div className="flex items-start gap-2 rounded-md bg-amber/10 p-3 text-amber"><AlertCircle size={15} className="mt-0.5 shrink-0" />
        <span>{summary.cause} · {guidance(summary.cause)}</span>
      </div>}
      {!item.history_available && <p className="text-amber">{t("原始历史已精简，仅展示保留的事件。", "History was trimmed. Only retained events are available.")}</p>}
      {item.reply && <div className="max-h-40 overflow-y-auto whitespace-pre-wrap rounded-lg bg-panel p-3 [overflow-wrap:anywhere]">{item.reply}</div>}
      <CheckList checks={item.checks} />
      {item.signoff ? <div className="flex items-center gap-2">
        <Pill tone={item.signoff.approved ? "ok" : "err"}>{item.signoff.approved ? t("人工已签收", "Accepted by reviewer") : t("人工已驳回", "Rejected by reviewer")}</Pill>
        <span className="text-tx3">{timestamp(item.signoff.reviewed_at)}</span>
      </div> : item.ended_at != null && item.checks.some(check => check.status === "manual") && <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="primary" disabled={busy} onClick={() => void sign(true)}>{t("签收全部人工项", "Accept manual checks")}</Button>
        <Button size="sm" disabled={busy} onClick={() => void sign(false)}>{t("驳回人工项", "Reject manual checks")}</Button>
      </div>}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="primary" onClick={() => { close(); archive(item); }}><FileText size={13} />{t("归档为文档", "Save as document")}</Button>
        <Button size="sm" disabled={!item.prompt} title={t("将原始目标、步骤摘要和验收项填入只读草稿。不会复制工具参数或授权。", "Draft the goal, step outline and checks without tool inputs or permissions.")}
          onClick={() => {
            const steps = outline(item);
            const prompt = steps.length ? [item.prompt, "", t("历史步骤（仅供核对，不自动重放）：", "Prior steps (for reference only, not automatic replay):"), ...steps].join("\n") : item.prompt;
            close();
            prepareTask({ prompt, policy: "readonly", parent_execution_id: id, rules: item.rules });
          }}><GitBranch size={13} />{t("复用为草稿", "Reuse as draft")}</Button>
        <Button size="sm" onClick={() => save(new Blob([reportText(item)], {type:"text/markdown"}), id + ".md")}><Download size={13} />{t("本轮报告", "Turn report")}</Button>
        <Button size="sm" onClick={() => void downloadBundle(item.run_id)}><Download size={13} />{t("会话交付包", "Run bundle")}</Button>
      </div>
    </>}
    {tab === "timeline" && <Timeline item={item} close={close} selected={selected} onSelect={index => { setSelected(index); setReport([]); }}
      setFrames={frames => setItem(previous => previous && { ...previous, frames })} />}
    {tab === "validation" && <>
      <p className="text-tx3">{t("只读复核：基于留存的最终答复和工具结果摘要，文件项检查当前任务目录。不会调用模型、重放操作或覆盖原验收。", "Recheck stored replies and tool previews. File checks use the current task directory. No model calls, action replay or result changes.")}</p>
      {step && <label className="flex items-center gap-2">
        <input type="checkbox" checked={through} onChange={event => { setThrough(event.target.checked); setReport([]); }} />
        {t("截至时间轴所选事件", "Through timeline event")} #{step.seq} · {stepTitle(step)}
      </label>}
      <RuleEditor rules={rules} onChange={next => { setRules(next); setReport([]); }} />
      <Button disabled={busy || !rules.length || !item.history_available} variant="primary" onClick={() => void recheck()}>
        <RotateCw size={14} />{t("重新验收", "Recheck")}
      </Button>
      <CheckList checks={report} />
    </>}
    {tab === "compare" && <Compare item={item} />}
    {tab === "schedule" && <RegressionSettings runId={item.run_id} />}
  </div>;
}

export const ExecutionPanel = memo(function ExecutionPanel({
  runId,
  initialOpen = false,
  onClose,
}: {
  runId: string;
  initialOpen?: boolean;
  onClose?: () => void;
}) {
  useLocale();
  const status = useEvents(state => state.byRun[runId]?.status);
  const [items, setItems] = useState<Execution[]>([]);
  const [selected, setSelected] = useState("");
  const [open, setOpen] = useState(initialOpen);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const active = status === "running" || status === "waiting_for_human";
  const handleClose = () => {
    setOpen(false);
    onClose?.();
  };
  useEffect(() => {
    if (!runId || !status || (!open && active)) return;
    const controller = new AbortController();
    let timer = 0;
    setLoading(true);
    const refresh = (attempt: number) => {
      get<{ items: Execution[] }>("/api/agent/runs/" + encodeURIComponent(runId) + "/executions", controller.signal).then(response => {
        if (controller.signal.aborted) return;
        if (!active && attempt < 2 && ["running", "waiting_for_human"].includes(response.items?.[0]?.status ?? "")) {
          timer = window.setTimeout(() => refresh(attempt + 1), 750 * (attempt + 1));
          return;
        }
        setItems(response.items ?? []);
        setSelected(previous => response.items?.some(row => row.execution_id === previous) && open ? previous : response.items?.[0]?.execution_id ?? "");
        setError("");
        setLoading(false);
      }).catch(reason => {
        if (!controller.signal.aborted) {
          setError(String(reason));
          setLoading(false);
        }
      });
    };
    timer = window.setTimeout(() => refresh(0), open ? 0 : 450);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [runId, status, revision, active, open]);
  if (!runId || !status || (!open && active)) return null;
  const latest = items[0];
  if (!open && !latest && !error) return null;
  return <div className="mx-auto w-full min-w-0 max-w-4xl shrink-0 px-4 pb-1">
    {!initialOpen && (
      <button type="button" onClick={() => setOpen(true)} className="flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-1 text-left text-[11px] text-tx3 hover:bg-accent/10 hover:text-tx">
        <History size={13} className="shrink-0" />
        <span className="min-w-0 flex-1 truncate">{t("归档与复现", "Archive & replay")}{latest && " · " + fmtMs(latest.summary.duration_ms)}</span>
        <ChevronRight size={13} />
      </button>
    )}
    <Dialog title={t("归档与复现", "Archive & replay")} width={880} open={open} onClose={handleClose}>
      <div className="mb-3 flex items-center gap-1">
        <div className="min-w-0 flex-1">
          <Select ariaLabel={t("执行轮次", "Execution")} value={selected} onChange={setSelected}
            options={items.map((row, index) => ({ value: row.execution_id,
              label: ["#" + (items.length - index), timestamp(row.started_at), label(row.status), row.baseline ? t("基线", "Baseline") : ""].filter(Boolean).join(" · ") }))} />
        </div>
        <IconButton label={t("刷新", "Refresh")} onClick={() => setRevision(previous => previous + 1)}><RotateCw size={14} /></IconButton>
        <IconButton label={t("关闭", "Close")} onClick={handleClose}><X size={16} /></IconButton>
      </div>
      {error ? (
        <p className="text-danger">{error}</p>
      ) : selected ? (
        <Review key={selected + revision} id={selected} close={handleClose}
          onPin={enabled => setItems(previous => previous.map(row => row.execution_id === selected ? { ...row, baseline: Number(enabled) } : row))} />
      ) : loading ? (
        <p className="py-6 text-center text-[11px] text-tx3">{t("正在读取执行记录…", "Loading execution history…")}</p>
      ) : (
        <p className="py-6 text-center text-[11px] text-tx3">{t("暂无已归档的执行记录", "No archived execution records yet")}</p>
      )}
    </Dialog>
  </div>;
});

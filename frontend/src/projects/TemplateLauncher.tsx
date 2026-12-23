import { useEffect, useState } from "react";
import { BookmarkPlus, Copy, FilePlus2, History, LayoutTemplate, PencilLine, Plus, Trash2 } from "lucide-react";
import { Button, EmptyState, IconButton, Input, Pill, Select, Textarea } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { bilingual as t } from "@/i18n/locale";
import { del, get, post, put } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { prepareTask, useTaskOptions, type TaskOptions } from "@/stores/taskOptions";
import { toast } from "@/stores/toast";
import { RuleEditor } from "./RuleEditor";
import { errorText, parametersFor, type Param, type TemplateDetail, type TemplateForm, type TemplateSummary } from "./projectTypes";

interface Props {
  runId?: string;
  compact?: boolean;
}

const blank: TemplateForm = {
  name: "", project_id: "", version: 0, prompt: "", parameters: [], rules: [], policy: "readonly",
  max_steps: 0, max_tokens: 0, max_cost_usd: 0,
};

const endpoint = "/api/task-templates";

function TemplateEditor({ form, set }: {
  form: TemplateForm;
  set: (next: Partial<TemplateForm>) => void;
}) {
  const parameters = parametersFor(form.prompt, form.rules, form.parameters);
  const kinds = [
    { value: "text", label: t("文本", "Text") }, { value: "number", label: t("数字", "Number") },
    { value: "url", label: t("地址", "URL") }, { value: "boolean", label: t("是 / 否", "Yes / No") },
  ];
  const limits = [
    ["max_steps", t("步数上限", "Steps"), 10000], ["max_tokens", t("Token 上限", "Tokens"), 100000000],
    ["max_cost_usd", t("费用上限 USD", "Budget USD"), 10000],
  ] as const;
  return <div className="space-y-3 text-[12px] text-tx2">
    <label className="block space-y-1"><span>{t("模板名称", "Template name")}</span>
        <Input value={form.name} maxLength={100} onChange={(event) => set({ name: event.target.value })} />
      </label>
    <label className="block space-y-1"><span>{t("任务要求", "Instructions")}</span>
      <Textarea rows={5} maxLength={12000} value={form.prompt} onChange={(event) => set({ prompt: event.target.value })}
        placeholder={t("例如：根据 {{版本}} 的检查结果整理测试报告。", "Example: Summarize test results for {{version}}.")} />
    </label>
    <p className="text-[11px] text-tx3">{t("在任务要求或验收期望值中输入 {{参数名}}，运行前填写。请移除密钥和个人信息。", "Use {{name}} in the instructions or expected values. Remove secrets and personal information.")}</p>
    {parameters.map((param) => <div className="flex items-center gap-2" key={param.name}>
      <code className="min-w-0 flex-1 truncate text-accent">{param.name}</code>
      <Select ariaLabel={param.name} options={kinds} value={param.kind} className="w-32" size="sm"
        onChange={(kind) => set({ parameters: parameters.map((item) => item.name === param.name ? { ...item, kind: kind as Param["kind"] } : item) })} />
    </div>)}
    <div className="space-y-2 border-t border-line pt-3">
      <div className="flex items-center justify-between gap-2">
        <span>{t("执行策略", "Execution policy")}</span>
        <Select ariaLabel={t("执行策略", "Execution policy")} value={form.policy} className="w-32" size="sm"
          options={[{ value: "readonly", label: t("只读", "Read-only") }, { value: "standard", label: t("标准", "Standard") }]}
          onChange={(policy) => set({ policy: policy === "standard" ? "standard" : "readonly" })} />
      </div>
      <p className="text-[11px] text-tx3">{form.policy === "readonly"
        ? t("只允许读取文档和已有证据，以及规划和验收。", "Only read documents and existing evidence, plan and validate.")
        : t("使用工作台默认工具权限，不复制原任务的授权。", "Use default workbench tools without copying grants from the original task.")}</p>
      <details open={!!(form.rules.length || form.max_steps || form.max_tokens || form.max_cost_usd)}>
        <summary className="cursor-pointer text-tx2">{t("预算与验收", "Budget and checks")}</summary>
      <div className="mt-3 grid grid-cols-3 gap-2">
        {limits.map(([key, title, max]) => <label className="space-y-1 text-[11px]" key={key}>
          <span>{title}</span>
          <Input type="number" min={0} step={key === "max_cost_usd" ? "any" : 1} max={max} placeholder="0" value={form[key] || ""}
            onChange={(event) => set({ [key]: Number(event.target.value) })} />
        </label>)}
      </div>
      <div className="mt-3 space-y-2">
      <span>{t("验收规则", "Validation rules")}</span>
      <RuleEditor rules={form.rules} onChange={(rules) => set({ rules })} />
      </div>
      </details>
    </div>
  </div>;
}

function FillTemplate({ form, values, onChange }: {
  form: TemplateForm;
  values: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
}) {
  return <div className="space-y-3 text-[12px]">
    <div className="flex flex-wrap items-center gap-2">
      <span className="min-w-0 truncate font-semibold">{form.name}</span><Pill>v{form.version}</Pill>
      <Pill tone="accent">{form.policy === "readonly" ? t("只读", "Read-only") : t("标准", "Standard")}</Pill>
    </div>
    <p className="max-h-44 overflow-auto whitespace-pre-wrap rounded-lg border border-line bg-bg p-3 leading-relaxed text-tx2 [overflow-wrap:anywhere]">{form.prompt}</p>
    {form.rules.length > 0 && <ul className="space-y-1 text-[11px] text-tx3">{form.rules.map((item, index) => <li key={index} className="[overflow-wrap:anywhere]">
      {item.name} · {item.kind} {[item.tool, item.path, item.expected].filter(Boolean).join(" · ")}
    </li>)}</ul>}
    {form.parameters.map((param) => {
      const value = Object.hasOwn(values, param.name) ? values[param.name] : "";
      const change = (next: string) => onChange({ ...values, [param.name]: next });
      return <div className="space-y-1" key={param.name}>
        <span>{param.name}</span>
        {param.kind === "boolean" ? <Select ariaLabel={param.name} className="w-full" value={value} onChange={change}
          placeholder={t("请选择", "Choose a value")} options={[{ value: "true", label: t("是", "Yes") }, { value: "false", label: t("否", "No") }]} /> :
          <Input aria-label={param.name} maxLength={1000} value={value} type={param.kind} placeholder={param.kind === "url" ? "https://" : ""} onChange={(event) => change(event.target.value)} />}
      </div>;
    })}
    <p className="text-[11px] text-tx3">{t("参数仅填入本次草稿。请在工作台核对后发送，不会自动运行。", "Values apply to this draft only. Review in Workbench before sending.")}</p>
  </div>;
}

function TemplateDialog({ runId, close }: Props & { close: () => void }) {
  const [mode, setMode] = useState<"list" | "edit" | "fill">("list");
  const [templates, setTemplates] = useState<TemplateSummary[]>([]);
  const [detail, setDetail] = useState<TemplateDetail>();
  const [form, setForm] = useState<TemplateForm>(blank);
  const [values, setValues] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [revision, setRevision] = useState("");
  const { confirm, confirmNode } = useConfirm();
  const open = (item: TemplateDetail, next: "edit" | "fill") => {
    setForm(item.template);
    setRevision(String(item.template.version));
    setDetail(item);
    setValues({});
    setMode(next);
  };
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    const load = async () => {
      if (!runId) {
        const library = await get<{ templates: TemplateSummary[] }>(endpoint, signal);
        setTemplates(library.templates);
      } else {
        const draft = await get<Partial<TemplateForm>>(endpoint + "/from-run/" + encodeURIComponent(runId), signal);
        const options = useTaskOptions.getState().byKey[runId];
        setForm({ ...blank, ...draft, policy: (options?.policy ?? draft.policy) === "standard" ? "standard" : "readonly",
          rules: options?.rules || draft.rules || [], max_steps: options?.max_steps ?? draft.max_steps ?? 0,
          max_tokens: options?.max_tokens ?? draft.max_tokens ?? 0, max_cost_usd: options?.max_cost_usd ?? draft.max_cost_usd ?? 0,
          project_id: "" });
        setMode("edit");
      }
    };
    void load().catch((err) => { if (!signal.aborted) setError(errorText(err)); }).finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [runId]);

  const act = async (action: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try { await action(); } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  };
  const save = async () => {
    const parameters = parametersFor(form.prompt, form.rules, form.parameters);
    const body = Object.fromEntries(Object.keys(blank).map((key) => [key, form[key as keyof TemplateForm]]));
    if (detail) await put(endpoint + "/" + detail.template.id, { ...body, parameters });
    else await post(endpoint, { ...body, parameters });
    toast(t("已保存任务模板", "Task template saved"));
    close();
  };
  const remove = async (item: TemplateSummary) => {
    if (!await confirm({ title: t("删除模板及其所有版本？", "Delete template and all revisions?"), text: item.name })) return;
    await del(endpoint + "/" + item.id + "?version=" + item.version);
    setTemplates((items) => items.filter((row) => row.id !== item.id));
  };
  const preview = async () => {
    if (!detail) return;
    const draft = await post<TaskOptions & { prompt: string }>(endpoint + "/" + detail.template.id + "/preview", { values, version: form.version });
    delete draft.project_id;
    prepareTask(draft);
    close();
  };
  const filtered = templates.filter((item) => item.name.toLowerCase().includes(filter.trim().toLowerCase()));
  const back = () => { setMode("list"); setError(""); setDetail(undefined); };
  const footer = <>
    {error && <p role="alert" className="w-full text-[11px] text-danger [overflow-wrap:anywhere]">{error}</p>}
    <Button disabled={busy} onClick={close}>{t("关闭", "Close")}</Button>
    {mode !== "list" && !runId && <Button disabled={busy} onClick={back}>{t("返回列表", "Back")}</Button>}
    {mode === "edit" && <Button variant="primary" disabled={busy || !form.name.trim() || !form.prompt.trim()} onClick={() => void act(save)}>{detail ? t("保存为新版本", "Save revision") : t("保存模板", "Save template")}</Button>}
    {mode === "fill" && <Button variant="primary" disabled={busy || form.parameters.some(({ name }) => !Object.hasOwn(values, name) || !values[name].trim())} onClick={() => void act(preview)}>{t("填入工作台", "Prepare draft")}</Button>}
  </>;
  return <>
    <Dialog open width={620} title={mode === "edit" ? t("编辑任务模板", "Edit task template") : t("任务模板", "Task templates")}
      onClose={busy ? undefined : close} footer={footer}>
      {(busy || loading) && <div className="py-4 text-center text-[12px] text-tx3">{t("处理中…", "Working…")}</div>}
      {!busy && !loading && mode === "list" && !runId && <div className="space-y-2">
        <div className="flex gap-2">
          <Input value={filter} placeholder={t("搜索模板", "Search templates")} onChange={(event) => setFilter(event.target.value)} />
          <Button onClick={() => { setDetail(undefined); setMode("edit"); setForm(blank); }}><Plus size={14} />{t("新建模板", "New template")}</Button>
        </div>
        {!filtered.length && <EmptyState title={templates.length ? t("暂无匹配模板", "No matching templates") : t("暂无模板", "No templates yet")}
          desc={templates.length ? t("请尝试其他关键词。", "Try another keyword.") : t("在这里新建，或从已有任务保存为模板。", "Create one here or save an existing task as a template.")} />}
        {filtered.map((item) => {
          const load = () => get<TemplateDetail>(endpoint + "/" + item.id);
          return <div key={item.id} className="flex flex-wrap items-center gap-1 rounded-lg border border-line bg-panel px-2 py-1.5">
            <div className="mr-auto min-w-[96px] flex-1">
              <p className="truncate text-[12px] font-medium">{item.name}</p>
              <p className="truncate text-[10px] text-tx3">v{item.version} · {fmtRelative(item.updated_at)}</p>
            </div>
            <IconButton label={t("编辑与版本", "Edit / history")} onClick={() => void act(async () => open(await load(), "edit"))}><PencilLine size={14} /></IconButton>
            <IconButton label={t("复制模板", "Duplicate")} onClick={() => void act(async () => {
              const copy = (await load()).template;
              setForm({ ...copy, project_id: "", version: 0, name: t("副本 · ", "Copy · ") + copy.name.slice(0, 90) });
              setDetail(undefined);
              setMode("edit");
            })}><Copy size={14} /></IconButton>
            <IconButton label={t("删除模板", "Delete")} onClick={() => void act(() => remove(item))}><Trash2 size={14} /></IconButton>
            <Button size="sm" onClick={() => void act(async () => open(await load(), "fill"))}><FilePlus2 size={12} />{t("使用", "Use")}</Button>
          </div>;
        })}
      </div>}
      {!busy && mode === "edit" && <>
        {detail && <div className="mb-3 flex flex-wrap items-center gap-2 text-[11px] text-tx3">
          <History size={14} />{t("载入历史版本", "Load revision")}
          <Select size="sm" ariaLabel={t("版本", "Revision")} value={revision} options={detail.revisions.map((row) => ({ value: String(row.version), label: "v" + row.version + " · " + fmtRelative(row.created_at) }))}
            onChange={(version) => void act(async () => {
              const snapshot = await get<Partial<TemplateForm>>(endpoint + "/" + detail.template.id + "/revisions/" + version);
              setRevision(version);
              setForm({ ...detail.template, ...snapshot });
            })} />
        </div>}
        {runId && <p className="mb-3 text-[11px] text-tx3">{t("仅提取最近一次任务要求，不复制附件、密钥和授权。", "Uses the latest request without attachments, secrets or permissions.")}</p>}
        <TemplateEditor form={form} set={(next) => setForm({ ...form, ...next })} />
      </>}
      {!busy && mode === "fill" && <FillTemplate form={form} values={values} onChange={setValues} />}
    </Dialog>
    {confirmNode}
  </>;
}

export function TemplateLauncher(props: Props) {
  const [show, setShow] = useState(false);
  const label = props.runId ? t("存为模板", "Save template") : t("任务模板", "Task templates");
  const Icon = props.runId ? BookmarkPlus : LayoutTemplate;
  return <>
    {props.compact ? <IconButton size="sm" label={label} onClick={() => setShow(true)}><Icon size={14} /></IconButton> :
      <Button size="sm" onClick={() => setShow(true)}><Icon size={13} />{label}</Button>}
    {show && <TemplateDialog {...props} close={() => setShow(false)} />}
  </>;
}

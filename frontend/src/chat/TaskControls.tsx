import { useEffect, useState } from "react";
import { ListChecks, SlidersHorizontal } from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Input, Select } from "@/components/ui/primitives";
import { bilingual as t } from "@/i18n/locale";
import { get } from "@/lib/api";
import { TemplateLauncher } from "@/projects/TemplateLauncher";
import { type TaskOptions, useTaskOptions } from "@/stores/taskOptions";
import { RuleEditor } from "@/projects/RuleEditor";

interface Resource { id: string; name: string; version: number }

function policyLabel(policy: TaskOptions["policy"]) {
  return policy === "readonly" ? t("只读分析", "Read only") : policy === "custom" ? t("自定义", "Custom") : t("标准执行", "Standard");
}

function Configure({ composerKey, close }: { composerKey: string; close: () => void }) {
  const [draft, setDraft] = useState<TaskOptions>(() => {
    const saved = useTaskOptions.getState().byKey[composerKey];
    return { ...saved, policy: saved?.policy ?? "standard", inherited: saved?.inherited ?? !saved?.policy };
  });
  const [skills, setSkills] = useState<Resource[]>([]);
  const [failed, setFailed] = useState(false);
  const [invalid, setInvalid] = useState(false);
  const update = (patch: Partial<TaskOptions>) => setDraft((prev) => ({ ...prev, ...patch }));
  useEffect(() => {
    const controller = new AbortController();
    const fail = () => { if (!controller.signal.aborted) setFailed(true); };
    void get<{skills: Resource[]}>("/api/knowledge/skills?enabled=true", controller.signal).then((data) => setSkills(data.skills ?? [])).catch(fail);
    return () => controller.abort();
  }, []);
  const apply = () => {
    if (draft.rules?.some((rule) => !rule.name.trim())) return setInvalid(true);
    useTaskOptions.getState().put(composerKey, draft);
    close();
  };
  const permissions = draft.permissions ?? [];
  const limits = [
    ["max_steps", t("步数上限", "Steps")], ["max_tokens", "Tokens"], ["max_cost_usd", t("费用上限 ($)", "Cost ($)")],
  ] as const;
  return <Dialog open onClose={close} width={580} title={t("任务设置", "Task settings")}
    description={t("执行策略沿用至下次调整。技能、验收和预算仅应用于本轮。", "Policy persists until changed. Skills, checks and budget apply to this turn.")}
    footer={<><Button onClick={close}>{t("取消", "Cancel")}</Button><Button variant="primary" onClick={apply}>{t("应用", "Apply")}</Button></>}>
    <div className="space-y-4 text-[12px] text-tx2">
      <div className="space-y-1"><span>{t("本轮技能", "Skill for this turn")}</span>
          <Select className="w-full" ariaLabel={t("本轮技能", "Skill for this turn")} value={draft.skill_id || ""}
            options={[{ value: "", label: t("不使用技能", "None") }, ...skills.map(({id,name,version}) => ({ value:id, label:name + " · v" + version }))]}
            onChange={(skill_id) => {
              const skill = skills.find(item => item.id === skill_id);
              update({skill_id: skill?.id, skill_name: skill?.name, skill_version: skill?.version});
            }} />
      </div>
      {failed && <p className="text-amber">{t("部分资源不可用，请重新打开设置重试。", "Some resources could not load. Reopen to retry.")}</p>}
      <div className="space-y-2 rounded-lg border border-line bg-panel2/50 p-3">
        <div className="grid grid-cols-3 gap-1 rounded-lg border border-line bg-bg p-1">
          {(["readonly", "standard", "custom"] as const).map((policy) => <button key={policy} type="button" aria-pressed={draft.policy === policy}
            className="rounded-md p-1.5 text-[11px] aria-pressed:bg-accent/15 aria-pressed:text-accent" onClick={() => update({policy, inherited: false, permissions: policy === draft.policy ? permissions : []})}>{policyLabel(policy)}</button>)}
        </div>
        <p className="text-[11px] leading-relaxed text-tx3">{draft.policy === "standard" ? t("沿用系统工具和授权设置，允许浏览器、网络及脚本执行。", "Uses existing tool permissions and approvals, including browser, network and scripts.") :
          t("仅限计划和验收；禁止网络工具、浏览器、脚本及密钥。模型仍会接收对话和所选内容。", "Planning and checks only. No network tools, browser, scripts or vault. The model still receives chat and selected content.")}</p>
        {draft.policy === "readonly" && <p className="text-[11px]">{t("允许只读文档与当前任务证据。", "Allows read-only access to documents and task evidence.")}</p>}
        {draft.policy === "custom" && <div className="flex flex-wrap gap-3">{[
          ["documents", t("读取文档", "Read docs")], ["evidence", t("读取证据", "Read evidence")], ["proposal", t("提议文档入库", "Propose document")],
        ].map(([value,label]) => <label key={value} className="flex items-center gap-1"><input type="checkbox" checked={permissions.includes(value)} onChange={(event) => update({inherited: false, permissions: event.target.checked ? [...permissions, value] : permissions.filter((item) => item !== value)})} />{label}</label>)}</div>}
      </div>
      <details open={!!(invalid || draft.rules?.length || draft.max_steps || draft.max_tokens || draft.max_cost_usd)}>
        <summary className="cursor-pointer text-tx2">{t("预算与验收", "Budget and checks")}</summary>
      <div className="my-3 grid grid-cols-3 gap-2">{limits.map(([key,label]) => <label key={key} className="space-y-1"><span>{label}</span>
        <Input type="number" min={0} step={key === "max_cost_usd" ? "any" : 1} placeholder={t("沿用默认", "Default")} value={draft[key] || ""}
          onChange={(event) => update({[key]: Math.max(0, Number(event.target.value))})} /></label>)}</div>
      <div className="space-y-2"><div className="flex items-center gap-1 font-medium text-tx"><ListChecks size={14} />{t("本轮独立验收", "Independent checks")}</div>
        <RuleEditor rules={draft.rules ?? []} onChange={(rules) => update({ rules })} />
        {invalid && <p role="alert" className="text-danger">{t("请填写验收项名称", "Name all checks")}</p>}
      </div>
      </details>
    </div>
  </Dialog>;
}

export function TaskControls({ composerKey, runId, disabled }: { composerKey:string; runId:string; disabled:boolean }) {
  const [open, setOpen] = useState(false);
  const options = useTaskOptions((state) => state.byKey[composerKey]);
  const active = options && (options.policy === "readonly" || options.policy === "custom" || options.skill_id || options.rules?.length || options.max_steps || options.max_tokens || options.max_cost_usd);
  return <>
    <button type="button" disabled={disabled} aria-label={t("任务设置", "Task settings")} title={t("任务设置", "Task settings") + " · " + policyLabel(options?.policy)} onClick={() => setOpen(true)}
      className={"inline-flex h-[26px] items-center gap-1 rounded-md px-1.5 text-[10.5px] hover:bg-panel2 hover:text-accent " + (active ? "bg-accent/10 text-accent" : "text-tx3")}>
      <SlidersHorizontal size={14} strokeWidth={1.7} />{active && <span className="hidden @[580px]:inline">{policyLabel(options?.policy)}</span>}
    </button>
    <TemplateLauncher runId={runId} compact />
    {open && <Configure composerKey={composerKey} close={() => setOpen(false)} />}
  </>;
}

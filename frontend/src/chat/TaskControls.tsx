import { useEffect, useState } from "react";
import { ListChecks, SlidersHorizontal } from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Input, Select } from "@/components/ui/primitives";
import { bilingual as t } from "@/i18n/locale";
import { get } from "@/lib/api";
import { loadSystemSettings } from "../settings/settingsApi";
import { TemplateLauncher } from "@/projects/TemplateLauncher";
import { type TaskOptions, useTaskOptions } from "@/stores/taskOptions";
import { RuleEditor } from "@/projects/RuleEditor";

interface Resource { id: string; name: string; version: number }

function policyLabel(policy: TaskOptions["policy"]) {
  return policy === "readonly" ? t("只读分析", "Read only") : policy === "custom" ? t("自定义", "Custom") : t("标准执行", "Standard");
}

function chromeOsLabel(os: string | undefined) {
  if (os === "linux") return "Linux x86_64";
  if (os === "macos") return "macOS";
  return "Windows";
}

function chromeOsShort(os: string | undefined) {
  if (os === "linux") return "Linux";
  if (os === "macos") return "macOS";
  if (os === "windows") return "Win";
  return "";
}

function Configure({ composerKey, close }: { composerKey: string; close: () => void }) {
  const [draft, setDraft] = useState<TaskOptions>(() => {
    const saved = useTaskOptions.getState().byKey[composerKey];
    return { ...saved, policy: saved?.policy ?? "standard", inherited: saved?.inherited ?? !saved?.policy };
  });
  const [skills, setSkills] = useState<Resource[]>([]);
  const [chromeInstalled, setChromeInstalled] = useState<boolean | null>(null);
  const [defaultEngine, setDefaultEngine] = useState<"chrome" | "firefox">("firefox");
  const [defaultChromeOs, setDefaultChromeOs] = useState<"windows" | "linux" | "macos">("windows");
  const [failed, setFailed] = useState(false);
  const [invalid, setInvalid] = useState(false);
  const update = (patch: Partial<TaskOptions>) => setDraft((prev) => ({ ...prev, ...patch }));
  useEffect(() => {
    const controller = new AbortController();
    const fail = () => { if (!controller.signal.aborted) setFailed(true); };
    void get<{skills: Resource[]}>("/api/knowledge/skills?enabled=true", controller.signal).then((data) => setSkills(data.skills ?? [])).catch(fail);
    void loadSystemSettings().then((s) => {
      if (controller.signal.aborted) return;
      setDefaultEngine(s.default_browser_engine === "chrome" ? "chrome" : "firefox");
      if (s.default_chrome_os === "windows" || s.default_chrome_os === "linux" || s.default_chrome_os === "macos") {
        setDefaultChromeOs(s.default_chrome_os);
      }
    }).catch(() => {});
    void get<{ runtimes?: { chrome_installed?: boolean } }>("/api/system/status", controller.signal)
      .then((d) => { if (!controller.signal.aborted) setChromeInstalled(Boolean(d.runtimes?.chrome_installed)); })
      .catch(() => {});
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
      <div className="space-y-1">
        <span>{t("浏览器引擎", "Browser engine")}</span>
        <Select className="w-full" ariaLabel={t("浏览器引擎", "Browser engine")}
          value={draft.browser_engine || ""}
          options={[
            { value: "", label: t("跟随默认设置（当前：" + (defaultEngine === "chrome" ? "Chrome" : "Firefox") + "）", "Follow default (" + (defaultEngine === "chrome" ? "Chrome" : "Firefox") + ")") },
            { value: "chrome", label: "Chrome（Chrome 159 + Patchright）" },
            { value: "firefox", label: "Firefox（Camoucat）" },
          ]}
          onChange={(val) => update({
            browser_engine: val as TaskOptions["browser_engine"],
            ...(val === "firefox" ? { chrome_os: "" } : {}),
          })} />
        {draft.browser_engine === "chrome" && chromeInstalled === false && (
          <p className="text-[11px] text-amber">{t("Chrome 运行时还未安装，请到「系统设置 → 运行环境」点击安装后再执行。", "Chrome runtime is not installed yet. Install it under Settings -> Runtimes first.")}</p>
        )}
      </div>
      {(draft.browser_engine === "chrome" || (!draft.browser_engine && defaultEngine === "chrome")) && (
        <div className="space-y-1">
          <span>{t("Chrome 指纹系统", "Chrome OS fingerprint")}</span>
          <Select className="w-full" ariaLabel={t("Chrome 指纹系统", "Chrome OS fingerprint")}
            value={draft.chrome_os || ""}
            options={[
              { value: "", label: t("跟随默认设置（当前：" + chromeOsLabel(defaultChromeOs) + "）", "Follow default (" + chromeOsLabel(defaultChromeOs) + ")") },
              { value: "windows", label: t("Windows（Win64 + 原生字体，默认推荐）", "Windows (Win64 + native fonts, recommended)") },
              { value: "linux", label: t("Linux x86_64（原生最高一致性）", "Linux x86_64 (highest native consistency)") },
              { value: "macos", label: t("macOS（MacIntel · UA/Client Hints）", "macOS (MacIntel · UA/Client Hints)") },
            ]}
            onChange={(val) => update({ chrome_os: val as TaskOptions["chrome_os"] })} />
        </div>
      )}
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
  const active = options && (options.policy === "readonly" || options.policy === "custom" || options.skill_id || options.rules?.length || options.max_steps || options.max_tokens || options.max_cost_usd || options.browser_engine || options.chrome_os);
  const engineTag = options?.browser_engine
    ? (options.browser_engine === "chrome"
      ? ("Chrome" + (options.chrome_os ? "·" + chromeOsShort(options.chrome_os) : ""))
      : "Firefox")
    : (options?.chrome_os ? "Chrome·" + chromeOsShort(options.chrome_os) : "");
  const skillTag = options?.skill_name ? `$${options.skill_name}` : options?.skill_id ? t("技能", "Skill") : "";
  const activeTags = [skillTag, engineTag, policyLabel(options?.policy)].filter(Boolean).join(" · ");
  return <>
    <button type="button" disabled={disabled} aria-label={t("任务设置", "Task settings")} title={t("任务设置", "Task settings") + " · " + activeTags} onClick={() => setOpen(true)}
      className={"inline-flex h-[26px] items-center gap-1 rounded-md px-1.5 text-[10.5px] hover:bg-panel2 hover:text-accent " + (active ? "bg-accent/10 text-accent" : "text-tx3")}>
      <SlidersHorizontal size={14} strokeWidth={1.7} />{active && <span className="hidden max-w-[200px] truncate @[580px]:inline">{activeTags}</span>}
    </button>
    <TemplateLauncher runId={runId} compact />
    {open && <Configure composerKey={composerKey} close={() => setOpen(false)} />}
  </>;
}

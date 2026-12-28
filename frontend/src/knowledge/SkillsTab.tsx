import { useEffect, useState } from "react";
import { FileArchive, Plus, RefreshCw, Trash2 } from "lucide-react";
import { Button, EmptyState, IconButton, Input, Pill, Switch } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { bilingual as bi } from "@/i18n/locale";
import { ApiError, del, get, put } from "@/lib/api";
import { SkillImport } from "./SkillImport";

export interface Skill {
  id: string;
  version: number;
  name: string;
  description: string;
  enabled: boolean;
  source: string;
}

const endpoint = "/api/knowledge/skills";

export function SkillsTab() {
  const [skills, setSkills] = useState<Skill[]>([]);
  const [query, setQuery] = useState("");
  const [importing, setImporting] = useState(false);
  const [detail, setDetail] = useState<{name: string; body: string} | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const { confirm, confirmNode } = useConfirm();

  async function load(action?: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action?.();
      setSkills((await get<{ skills: Skill[] }>(endpoint)).skills);
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : bi("技能库暂不可用", "Skills unavailable"));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void load(); }, []);

  async function inspect(skill: Skill) {
    setBusy(true);
    try {
      const data = await get<{body: string}>(endpoint + "/" + skill.id);
      setDetail({name: skill.name, body: data.body});
    } catch {
      setError(bi("无法读取技能，请刷新重试。", "Could not read skill. Refresh and retry."));
    } finally {
      setBusy(false);
    }
  }

  async function remove(skill: Skill) {
    if (await confirm({ title: bi("删除技能？", "Delete skill?"), text: skill.name })) {
      void load(() => del(endpoint + "/" + skill.id + "?version=" + skill.version));
    }
  }

  const visible = skills.filter(item => (item.name + " " + item.description).toLowerCase().includes(query.trim().toLowerCase()));
  return <section className="grid min-w-0 gap-3 text-[12px]">
    <header className="flex flex-wrap items-center gap-2">
      <h3 className="flex-1 text-[14px] font-semibold">{bi("技能库", "Skills")}</h3>
      <IconButton label={bi("刷新", "Refresh")} disabled={busy} onClick={() => void load()}><RefreshCw size={14} strokeWidth={1.7} /></IconButton>
      <Button size="sm" variant="primary" disabled={busy} onClick={() => setImporting(true)}><Plus size={14} strokeWidth={1.7} />{bi("导入技能", "Import skills")}</Button>
    </header>
    <p className="text-tx3">{bi("在工作台输入 $ 选择技能，或在任务设置中指定。仅对本轮生效。", "Type $ in chat or choose a skill in task settings. Applies to one turn only.")}</p>
    {error && <p role="alert" className="text-danger">{error}</p>}
    {skills.length > 0 && <Input type="search" placeholder={bi("搜索技能名称或描述", "Search names or descriptions")} value={query} onChange={event => setQuery(event.target.value)} />}
    {!visible.length && !busy && !error && (skills.length ? <EmptyState icon={FileArchive} title={bi("没有匹配的技能", "No matches")} /> :
      <div className="jh-surface rounded-[11px]">
        <EmptyState
          icon={FileArchive}
          title={bi("还没有技能", "No skills yet")}
          desc={bi("从 ZIP 或 GitHub 仓库添加第一个技能", "Add your first skill from a ZIP or GitHub repository")}
        >
          <Button size="sm" variant="primary" onClick={() => setImporting(true)}><Plus size={13} />{bi("导入技能", "Import skills")}</Button>
        </EmptyState>
      </div>)}
    {visible.map(skill => <article key={skill.id} className="jh-surface flex items-center gap-3 rounded-[11px] p-3 transition-colors hover:border-[var(--jh-line-strong)]">
      <button className="grid min-w-0 flex-1 gap-1 text-left hover:text-accent" disabled={busy} onClick={() => void inspect(skill)}>
        <span className="flex items-center gap-2"><strong className="truncate whitespace-nowrap font-mono">${skill.name}</strong>{!skill.enabled && <Pill>{bi("停用", "Disabled")}</Pill>}</span>
        <span className="line-clamp-2 break-words text-tx2">{skill.description}</span>
        <span className="truncate text-[11px] text-tx3">{skill.source === "zip" ? "ZIP" : skill.source}</span>
      </button>
      <Switch label={skill.name} on={skill.enabled} disabled={busy} onToggle={() => void load(() => put(endpoint + "/" + skill.id, {version: skill.version, enabled: !skill.enabled}))} />
      <IconButton label={bi("删除技能", "Delete skill")} disabled={busy} onClick={() => void remove(skill)}><Trash2 size={14} strokeWidth={1.7}/></IconButton>
    </article>)}
    {detail && <Dialog open title={detail.name} width={660} onClose={() => setDetail(null)}><pre className="whitespace-pre-wrap break-words text-xs text-tx2">{detail.body}</pre></Dialog>}
    {importing && <SkillImport installed={skills} close={() => setImporting(false)} done={() => { setImporting(false); setQuery(""); void load(); }} />}
    {confirmNode}
  </section>;
}

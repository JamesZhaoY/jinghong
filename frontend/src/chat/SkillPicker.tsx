import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { X } from "lucide-react";
import { bilingual as bi } from "@/i18n/locale";
import type { Skill } from "@/knowledge/SkillsTab";
import { get } from "@/lib/api";
import { useTaskOptions } from "@/stores/taskOptions";
import { useUi } from "@/stores/ui";

export function useSkillPicker(key: string, text: string, available: boolean, clear: () => void) {
  const name = useTaskOptions(state => state.byKey[key]?.skill_name);
  const [query, setQuery] = useState<string | null>(null);
  const [skills, setSkills] = useState<Skill[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [index, setIndex] = useState(0);
  const active = useRef<HTMLButtonElement>(null);
  const open = available && query !== null && text === "$" + query;
  const matches = skills?.filter(skill => skill.name.startsWith(query?.toLowerCase() ?? "")) ?? [];
  const close = () => setQuery(null);

  useEffect(() => { setQuery(null); }, [key, available]);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setFailed(false);
    setSkills(null);
    void get<{skills: Skill[]}>("/api/knowledge/skills?enabled=true", controller.signal).then(data => {
      if (!controller.signal.aborted) setSkills(data.skills);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [open]);
  useEffect(() => { if (open) active.current?.scrollIntoView({ block: "nearest" }); }, [open, index, query, skills]);

  function change(value: string) {
    setIndex(0);
    setQuery(available && /^\$(?:[a-z][a-z0-9-]{0,63})?$/i.test(value) ? value.slice(1) : null);
  }

  function select(skill?: Skill) {
    const store = useTaskOptions.getState();
    store.put(key, { ...store.byKey[key], skill_id: skill?.id, skill_version: skill?.version, skill_name: skill?.name });
    close();
    if (skill) clear();
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!open || !["ArrowUp", "ArrowDown", "Tab", "Enter", "Escape"].includes(event.key)) return false;
    if (event.key === "Tab" && (!matches.length || event.shiftKey)) { close(); return false; }
    event.preventDefault();
    event.stopPropagation();
    if (event.key === "Escape") close();
    else if (event.key === "Enter" || event.key === "Tab") {
      if (matches[index]) select(matches[index]);
    } else if (matches.length) setIndex((index + (event.key === "ArrowUp" ? -1 : 1) + matches.length) % matches.length);
    return true;
  }

  const panel = available && <>
    {name && <button type="button" className="mx-3 mt-2 inline-flex max-w-[90%] items-center gap-1 rounded-md bg-accent/10 px-2 py-1 font-mono text-xs text-accent" aria-label={bi("移除技能 ", "Remove skill ") + name} onClick={() => select()}>
      <span className="truncate">${name}</span><X size={12} />
    </button>}
    {open && <div className="mx-2 mt-2 max-h-[min(24dvh,180px)] overflow-y-auto rounded-lg border border-line bg-panel p-1 text-xs" onMouseDown={event => event.preventDefault()}>
      {failed ? <p role="alert" className="p-2 text-danger">{bi("技能加载失败", "Could not load skills")}</p> : !skills ? <p className="p-2">{bi("加载技能…", "Loading skills…")}</p> : !matches.length ?
        <button type="button" className="p-2 text-tx2 hover:text-accent" onClick={() => { close(); clear(); useUi.getState().setSettingsTab("skills"); useUi.getState().setView("settings"); }}>{bi("暂无匹配技能 · 打开技能库", "No matches · Open skills")}</button> :
        matches.map((skill, position) => <button type="button" key={skill.id} ref={position === index ? active : undefined} onClick={() => select(skill)} aria-current={position === index}
          className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-accent/10 aria-[current=true]:bg-accent/15">
          <span className="max-w-[55%] shrink-0 truncate font-mono text-accent">${skill.name}</span><span className="truncate text-tx3">{skill.description}</span>
        </button>)}
    </div>}
  </>;
  return { panel, open, change, close, onKeyDown };
}

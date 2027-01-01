import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Check, Sparkles, X } from "lucide-react";
import { bilingual as bi } from "@/i18n/locale";
import type { Skill } from "@/knowledge/SkillsTab";
import { get } from "@/lib/api";
import { toast } from "@/stores/toast";
import {
  getNormalizedSkills,
  MAX_SKILLS_PER_TURN,
  useTaskOptions,
  withNormalizedSkills,
} from "@/stores/taskOptions";
import { useUi } from "@/stores/ui";

interface SkillMention {
  start: number;
  end: number;
  query: string;
}

function detectSkillMention(value: string, caret: number): SkillMention | null {
  const safeCaret = Math.max(0, Math.min(value.length, caret));
  const before = value.slice(0, safeCaret);
  const match = /(^|[\s，。；、])\$([a-z0-9-]{0,64})$/i.exec(before);
  if (!match) return null;
  const start = safeCaret - match[2].length - 1;
  return { start, end: safeCaret, query: match[2] };
}

export function useSkillPicker(
  key: string,
  text: string,
  available: boolean,
  onReplaceText: (nextText: string, caret: number) => void,
  canRemoveChip = true,
) {
  const taskOpt = useTaskOptions((state) => state.byKey[key]);
  const selectedSkills = useMemo(() => getNormalizedSkills(taskOpt), [taskOpt]);
  const selectedIds = useMemo(() => new Set(selectedSkills.map((s) => s.id)), [selectedSkills]);
  const [mention, setMention] = useState<SkillMention | null>(null);
  const [skills, setSkills] = useState<Skill[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [index, setIndex] = useState(0);
  const active = useRef<HTMLButtonElement>(null);

  const open =
    available &&
    mention !== null &&
    text.slice(mention.start, mention.end) === `$${mention.query}`;

  const matches = useMemo(() => {
    if (!skills) return [];
    const q = (mention?.query ?? "").trim().toLowerCase();
    if (!q) return skills;
    const prefix: Skill[] = [];
    const contains: Skill[] = [];
    for (const skill of skills) {
      const n = skill.name.toLowerCase();
      if (n.startsWith(q)) prefix.push(skill);
      else if (n.includes(q) || skill.description.toLowerCase().includes(q)) contains.push(skill);
    }
    return [...prefix, ...contains];
  }, [skills, mention?.query]);

  const close = () => setMention(null);

  useEffect(() => {
    setMention(null);
  }, [key, available]);

  // Load enabled skills when dropdown opens OR when any mounted skill is missing its cached name.
  const unresolvedIdsKey = selectedSkills
    .filter((s) => !s.name)
    .map((s) => s.id)
    .join(",");
  const needResolveName = Boolean(unresolvedIdsKey);
  useEffect(() => {
    if (!open && !needResolveName) return;
    const controller = new AbortController();
    if (open) {
      setFailed(false);
      setSkills(null);
    }
    void get<{ skills: Skill[] }>("/api/knowledge/skills?enabled=true", controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        const list = Array.isArray(data?.skills) ? data.skills : [];
        setSkills(list);
        if (needResolveName) {
          const store = useTaskOptions.getState();
          const cur = store.byKey[key];
          const curSkills = getNormalizedSkills(cur);
          let changed = false;
          const resolved = curSkills.map((item) => {
            if (item.name) return item;
            const found = list.find((s) => s.id === item.id);
            if (!found) return item;
            changed = true;
            return { id: item.id, name: found.name, version: item.version || found.version };
          });
          if (changed) {
            store.put(key, withNormalizedSkills(cur, resolved));
          }
        }
      })
      .catch(() => {
        if (!controller.signal.aborted && open) setFailed(true);
      });
    return () => controller.abort();
  }, [open, needResolveName, unresolvedIdsKey, key]);

  useEffect(() => {
    if (open) active.current?.scrollIntoView({ block: "nearest" });
  }, [open, index, mention?.query, skills]);

  function change(value: string, caret?: number) {
    setIndex(0);
    if (!available) {
      setMention(null);
      return;
    }
    setMention(detectSkillMention(value, caret ?? value.length));
  }

  function removeSkill(skillId: string) {
    const store = useTaskOptions.getState();
    const prev = store.byKey[key];
    const nextList = getNormalizedSkills(prev).filter((s) => s.id !== skillId);
    store.put(key, withNormalizedSkills(prev, nextList));
  }

  function selectSkill(skill?: Pick<Skill, "id" | "name" | "version">, stripMention = true) {
    const store = useTaskOptions.getState();
    const prev = store.byKey[key];
    let updated = true;
    if (skill) {
      const current = getNormalizedSkills(prev);
      const existingIdx = current.findIndex((s) => s.id === skill.id);
      if (existingIdx >= 0) {
        const nextList = current.slice();
        nextList[existingIdx] = { id: skill.id, name: skill.name, version: skill.version };
        store.put(key, withNormalizedSkills(prev, nextList));
      } else if (current.length >= MAX_SKILLS_PER_TURN) {
        updated = false;
        toast(bi(`单轮最多组合 ${MAX_SKILLS_PER_TURN} 个技能`, `Up to ${MAX_SKILLS_PER_TURN} skills per turn`), true);
      } else {
        store.put(key, withNormalizedSkills(prev, [...current, { id: skill.id, name: skill.name, version: skill.version }]));
      }
    } else {
      store.put(key, withNormalizedSkills(prev, []));
    }
    const activeMention = mention;
    close();
    if (skill && updated && stripMention && activeMention) {
      const before = text.slice(0, activeMention.start);
      const after = text.slice(activeMention.end);
      const cleaned = before
        ? `${before}${after}`.replace(/[ \t]+$/, "")
        : `${before}${after}`.replace(/^[ \t]+/, "");
      onReplaceText(cleaned, Math.min(activeMention.start, cleaned.length));
    }
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!open || !["ArrowUp", "ArrowDown", "Tab", "Enter", "Escape"].includes(event.key)) return false;
    if (event.key === "Tab" && (!matches.length || event.shiftKey)) {
      close();
      return false;
    }
    event.preventDefault();
    event.stopPropagation();
    if (event.key === "Escape") close();
    else if (event.key === "Enter" || event.key === "Tab") {
      if (matches[index]) selectSkill(matches[index], true);
    } else if (matches.length) {
      setIndex((index + (event.key === "ArrowUp" ? -1 : 1) + matches.length) % matches.length);
    }
    return true;
  }

  const chip = selectedSkills.length > 0 ? (
    <>
      {selectedSkills.map((item) => {
        const displayName = item.name || item.id;
        const ver = Number(item.version ?? 0);
        return (
          <span
            key={item.id}
            data-skill-chip={item.id}
            className="inline-flex h-[22px] max-w-[260px] items-center gap-1 rounded-md border border-teal/35 bg-teal/10 px-1.5 text-[10.5px] text-tx"
            title={bi("已引用技能：", "Referenced skill: ") + `$${displayName}` + (ver > 0 ? ` · v${ver}` : "")}
          >
            <Sparkles size={11} className="flex-none text-teal" strokeWidth={1.8} />
            <span className="truncate font-mono font-medium text-teal">${displayName}</span>
            {ver > 0 && <span className="flex-none font-mono text-[9.5px] text-tx3">v{ver}</span>}
            {canRemoveChip && (
              <button
                type="button"
                aria-label={bi("移除技能 ", "Remove skill ") + displayName}
                className="grid place-items-center rounded text-tx3 hover:text-tx"
                onClick={() => removeSkill(item.id)}
              >
                <X size={11} strokeWidth={1.9} />
              </button>
            )}
          </span>
        );
      })}
    </>
  ) : null;

  const dropdown = open ? (
    <div
      data-skill-dropdown
      className="mx-2 mt-2 max-h-[min(24dvh,180px)] overflow-y-auto rounded-lg border border-line bg-panel p-1 text-xs shadow-sm"
      onMouseDown={(event) => event.preventDefault()}
    >
      {selectedSkills.length > 0 && (
        <div className="flex items-center justify-between px-2 pb-1 pt-0.5 text-[10px] text-tx3">
          <span>{bi(`本轮已组合 ${selectedSkills.length} / ${MAX_SKILLS_PER_TURN} 个技能`, `${selectedSkills.length} / ${MAX_SKILLS_PER_TURN} skills mounted`)}</span>
          {selectedSkills.length >= MAX_SKILLS_PER_TURN && (
            <span className="text-amber">{bi("已达上限", "Limit reached")}</span>
          )}
        </div>
      )}
      {failed ? (
        <p role="alert" className="p-2 text-danger">{bi("技能加载失败", "Could not load skills")}</p>
      ) : !skills ? (
        <p className="p-2 text-tx3">{bi("加载技能…", "Loading skills…")}</p>
      ) : !matches.length ? (
        <button
          type="button"
          className="p-2 text-tx2 hover:text-accent"
          onClick={() => {
            close();
            useUi.getState().setSettingsTab("skills");
            useUi.getState().setView("settings");
          }}
        >
          {bi("暂无匹配技能 · 打开技能库", "No matches · Open skills")}
        </button>
      ) : (
        matches.map((skill, position) => {
          const isPicked = selectedIds.has(skill.id);
          return (
            <button
              type="button"
              key={skill.id}
              ref={position === index ? active : undefined}
              onClick={() => selectSkill(skill, true)}
              aria-current={position === index}
              className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-teal/10 aria-[current=true]:bg-teal/15"
            >
              {isPicked ? (
                <Check size={11} className="shrink-0 text-teal" strokeWidth={2.2} />
              ) : (
                <Sparkles size={11} className="shrink-0 text-teal" strokeWidth={1.8} />
              )}
              <span className="max-w-[50%] shrink-0 truncate font-mono text-teal">${skill.name}</span>
              <span className="truncate text-tx3">{skill.description}</span>
              <span className="ml-auto shrink-0 font-mono text-[10px] text-tx3">
                {isPicked ? bi("已选 · ", "Mounted · ") : ""}v{skill.version}
              </span>
            </button>
          );
        })
      )}
    </div>
  ) : null;

  return { chip, dropdown, open, change, close, onKeyDown, selectSkill, removeSkill, selectedSkills, hasSkill: selectedSkills.length > 0 };
}

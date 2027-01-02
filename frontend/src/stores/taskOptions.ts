import { create } from "zustand";
import { useUi } from "./ui";
import { onRunRemoved } from "./runs";

export interface ValidationRule {
  name: string;
  kind: "contains" | "json_equals" | "http_status" | "file_exists" | "manual" | "answer_min_chars" | "tool_succeeded" | "tool_limit";
  path?: string;
  expected?: string;
  tool?: string;
}

export interface SkillOptionRef {
  id: string;
  name?: string;
  version?: number;
}

export const MAX_SKILLS_PER_TURN = 6;

export interface TaskOptions {
  inherited?: boolean;
  browser_engine?: "chrome" | "firefox" | "";
  chrome_os?: "windows" | "linux" | "macos" | "";
  humanize?: "off" | "balanced" | "strict" | "";
  browser_profile_id?: string;
  policy?: "standard" | "readonly" | "custom";
  permissions?: string[];
  project_id?: string;
  template_id?: string;
  parent_execution_id?: string;
  skill_id?: string;
  skill_name?: string;
  skill_version?: number;
  skills?: SkillOptionRef[];
  rules?: ValidationRule[];
  max_steps?: number;
  max_tokens?: number;
  max_cost_usd?: number;
}

export function getNormalizedSkills(opt?: TaskOptions | null): SkillOptionRef[] {
  if (!opt) return [];
  const raw: SkillOptionRef[] = [];
  if (Array.isArray(opt.skills) && opt.skills.length > 0) {
    raw.push(...opt.skills);
  } else if (opt.skill_id) {
    raw.push({ id: opt.skill_id, name: opt.skill_name, version: opt.skill_version });
  }
  const out: SkillOptionRef[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const id = String(item?.id ?? "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const version = Number(item?.version ?? 0);
    out.push({
      id,
      ...(item?.name ? { name: String(item.name).trim() } : {}),
      ...(Number.isFinite(version) && version > 0 ? { version: Math.trunc(version) } : {}),
    });
    if (out.length >= MAX_SKILLS_PER_TURN) break;
  }
  return out;
}

export function withNormalizedSkills(
  prev: TaskOptions | undefined,
  nextSkills: SkillOptionRef[],
): TaskOptions | undefined {
  const deduped = getNormalizedSkills({ skills: nextSkills });
  const next: TaskOptions = { ...(prev ?? {}) };
  if (deduped.length > 0) {
    next.skills = deduped;
    next.skill_id = deduped[0].id;
    next.skill_name = deduped[0].name;
    next.skill_version = deduped[0].version;
  } else {
    delete next.skills;
    delete next.skill_id;
    delete next.skill_name;
    delete next.skill_version;
  }
  return Object.keys(next).length > 0 ? next : undefined;
}

export function serializeTaskOptionsPayload(opt?: TaskOptions | null): {
  max_steps?: number;
  max_tokens?: number;
  max_cost_usd?: number;
  task_options: Record<string, unknown>;
} {
  const { max_steps, max_tokens, max_cost_usd, inherited, ...rest } = opt ?? {};
  const task_options: Record<string, unknown> = { ...rest };
  delete task_options.skill_name;
  if (inherited) {
    delete task_options.policy;
    delete task_options.permissions;
  }
  const normSkills = getNormalizedSkills(opt);
  if (normSkills.length > 0) {
    // Explicitly strip `name` so Pydantic ConfigDict(extra="forbid") accepts SkillRef items.
    task_options.skills = normSkills.map(({ id, version }) => ({
      id,
      version: Number(version ?? 0),
    }));
    task_options.skill_id = normSkills[0].id;
    task_options.skill_version = Number(normSkills[0].version ?? 0);
  } else {
    delete task_options.skills;
    delete task_options.skill_id;
    delete task_options.skill_version;
  }
  return { max_steps, max_tokens, max_cost_usd, task_options };
}

export const useTaskOptions = create<{
  byKey: Record<string, TaskOptions>;
  put: (key: string, next?: TaskOptions) => void;
}>((set) => ({
  byKey: {},
  put: (key, next) => set((state) => {
    const byKey = { ...state.byKey };
    delete byKey[key];
    if (next) byKey[key] = next;
    for (const old of Object.keys(byKey).slice(0, -80)) delete byKey[old];
    return { byKey };
  }),
}));

export function prepareTask({ prompt, ...options }: TaskOptions & { prompt: string }) {
  useUi.getState().startNewRunWithDraft(prompt);
  const key = "draft:main:" + useUi.getState().draftRevision;
  useTaskOptions.getState().put(key, options);
}

onRunRemoved((runId) => useTaskOptions.getState().put(runId));

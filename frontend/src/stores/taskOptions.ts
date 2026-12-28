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

export interface TaskOptions {
  inherited?: boolean;
  browser_engine?: "chrome" | "firefox" | "";
  chrome_os?: "windows" | "linux" | "macos" | "";
  policy?: "standard" | "readonly" | "custom";
  permissions?: string[];
  project_id?: string;
  template_id?: string;
  parent_execution_id?: string;
  skill_id?: string;
  skill_name?: string;
  skill_version?: number;
  rules?: ValidationRule[];
  max_steps?: number;
  max_tokens?: number;
  max_cost_usd?: number;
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

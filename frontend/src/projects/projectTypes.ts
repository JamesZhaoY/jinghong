import type { ValidationRule } from "@/stores/taskOptions";
import { ApiError } from "@/lib/api";
import { bilingual as t } from "@/i18n/locale";

export type TemplateSummary = { id: string; name: string; version: number; project_id: string; updated_at: number };
export type Param = { name: string; kind: "url" | "text" | "number" | "boolean" };
export type TemplateForm = {
  name: string;
  project_id: string;
  version: number;
  prompt: string;
  parameters: Param[];
  rules: ValidationRule[];
  policy: "standard" | "readonly";
  max_steps: number;
  max_tokens: number;
  max_cost_usd: number;
};
export type TemplateDetail = {
  template: TemplateForm & TemplateSummary;
  revisions: { version: number; created_at: number }[];
};

export function errorText(error: unknown) {
  if (error instanceof ApiError) {
    if (error.status === 422) return t("请核对必填项和字段长度", "Please check required fields and their lengths");
    if (error.status === 409) return t("内容已在其他窗口变更，请刷新后重试", "Content changed in another tab. Refresh and retry.");
    return error.detail;
  }
  return t("无法完成操作，请稍后重试", "Unable to complete the action. Please retry.");
}

export function parametersFor(prompt: string, rules: ValidationRule[], params: Param[]): Param[] {
  const text = [prompt, ...rules.map((rule) => rule.expected || "")].join("\n");
  const names = new Set(Array.from(text.matchAll(/\{\{([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,39})\}\}/g), (match) => match[1]));
  return Array.from(names, (name) => params.find((param) => param.name === name) ?? { name, kind: "text" });
}

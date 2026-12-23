import { Plus, X } from "lucide-react";
import { Button, IconButton, Input, Select } from "@/components/ui/primitives";
import { bilingual as t } from "@/i18n/locale";
import type { ValidationRule } from "@/stores/taskOptions";

type Kind = ValidationRule["kind"];

export function RuleEditor({ rules, onChange }: { rules: ValidationRule[]; onChange: (rules: ValidationRule[]) => void }) {
  const labels: Record<Kind, string> = {
    contains: t("包含文本", "Contains text"),
    json_equals: t("JSON 字段相等", "JSON field equals"),
    http_status: t("HTTP 状态码", "HTTP status"),
    file_exists: t("文件存在", "File exists"),
    manual: t("人工确认", "Manual review"),
    answer_min_chars: t("回复最少字数", "Minimum answer length"),
    tool_succeeded: t("工具执行成功", "Tool succeeded"),
    tool_limit: t("工具调用上限", "Tool call limit"),
  };
  const options = Object.entries(labels).map(([value, label]) => ({ value, label }));
  const replace = (index: number, next: ValidationRule) => onChange(rules.map((item, idx) => index === idx ? next : item));
  return <div className="space-y-2">
    {rules.map((rule, index) => {
      const field = (key: "name" | "path" | "expected" | "tool", hint: string, maxLength: number) => (
        <Input aria-label={hint} placeholder={hint} value={rule[key] ?? ""} maxLength={maxLength}
          onChange={(event) => replace(index, { ...rule, [key]: event.target.value })} />
      );
      return <div key={index} className="space-y-2 rounded-lg border border-line bg-panel/60 p-2">
        <div className="flex items-center gap-1.5">
          {field("name", t("验收项名称", "Check name"), 120)}
          <IconButton label={t("移除验收项", "Remove check")} onClick={() => onChange(rules.filter((_, idx) => idx !== index))}><X size={14} /></IconButton>
        </div>
        <div className="grid gap-1.5 sm:grid-cols-2">
          <Select ariaLabel={t("验收方式", "Check type")} options={options} value={rule.kind}
            onChange={(kind) => replace(index, { kind: kind as Kind, name: rule.name })} />
          {rule.kind === "file_exists" && field("path", "artifacts/report.md", 320)}
          {rule.kind === "json_equals" && field("path", t("字段路径，如 data.count", "Field path, e.g. data.count"), 320)}
          {["tool_succeeded", "http_status", "json_equals", "tool_limit"].includes(rule.kind) && field("tool", rule.kind === "tool_succeeded" ? t("工具名称", "Tool name") : t("工具名称（可选）", "Tool name (optional)"), 100)}
          {!["file_exists", "manual", "tool_succeeded"].includes(rule.kind) && field("expected", rule.kind === "http_status" ? "200" : t("期望值", "Expected value"), 500)}
        </div>
      </div>;
    })}
    <Button size="sm" disabled={rules.length >= 20} onClick={() => onChange([...rules, { name: "", kind: "contains" }])}>
      <Plus size={13} />{t("添加验收项", "Add check")}
    </Button>
  </div>;
}

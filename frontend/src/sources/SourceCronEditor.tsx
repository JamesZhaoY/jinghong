import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CalendarClock,
  Check,
  Clock,
  Loader2,
  Save,
} from "lucide-react";
import { bilingual, getLocale, useLocaleKey } from "@/i18n/locale";
import { fmtRelative } from "@/lib/format";
import { toast } from "@/stores/toast";
import { Button, Input, Pill, Select, Switch } from "@/components/ui/primitives";
import { cn } from "@/components/ui/cn";
import {
  getSourceCron,
  previewSourceCron,
  updateSourceCron,
  type CronPreviewResponse,
  type SourceScriptWithCron,
} from "./sourceJobsApi";

export interface SourceCronEditorProps {
  source: SourceScriptWithCron;
  params?: Record<string, unknown>;
  onUpdated?: (source: SourceScriptWithCron) => void;
  className?: string;
}

type PresetKey = "every_15m" | "hourly" | "daily_08" | "weekly_mon_09" | "custom";

const PRESET_EXPR: Record<Exclude<PresetKey, "custom">, string> = {
  every_15m: "*/15 * * * *",
  hourly: "0 * * * *",
  daily_08: "0 8 * * *",
  weekly_mon_09: "0 9 * * 1",
};

const COMMON_TIMEZONES = [
  "UTC",
  "Asia/Shanghai",
  "Asia/Hong_Kong",
  "Asia/Singapore",
  "Asia/Tokyo",
  "America/New_York",
  "America/Los_Angeles",
  "Europe/London",
  "Europe/Berlin",
];

function detectPreset(expr: string): PresetKey {
  const norm = expr.trim().replace(/\s+/g, " ");
  for (const [k, v] of Object.entries(PRESET_EXPR)) {
    if (norm === v) return k as Exclude<PresetKey, "custom">;
  }
  return "custom";
}

function formatRunTimestamp(tsSec: number, tzName: string): string {
  try {
    return new Intl.DateTimeFormat(getLocale(), {
      timeZone: tzName || "UTC",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      weekday: "short",
      hour12: false,
    }).format(new Date(tsSec * 1000));
  } catch {
    return new Date(tsSec * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC";
  }
}

export function SourceCronEditor({
  source,
  params,
  onUpdated,
  className,
}: SourceCronEditorProps) {
  useLocaleKey();

  const browserTz = useMemo(() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    } catch {
      return "UTC";
    }
  }, []);

  const tzOptions = useMemo(() => {
    const list = COMMON_TIMEZONES.includes(browserTz)
      ? COMMON_TIMEZONES
      : [browserTz, ...COMMON_TIMEZONES];
    return list.map((tz) => ({ value: tz, label: tz }));
  }, [browserTz]);

  const initialExpr = source.schedule_cron?.trim() || "0 8 * * *";
  const initialTz = source.schedule_tz?.trim() || browserTz || "UTC";

  const [enabled, setEnabled] = useState<boolean>(Boolean(source.schedule_enabled));
  const [cronExpr, setCronExpr] = useState<string>(initialExpr);
  const [preset, setPreset] = useState<PresetKey>(() => detectPreset(initialExpr));
  const [tzName, setTzName] = useState<string>(initialTz);
  const [nextRunAt, setNextRunAt] = useState<number>(Number(source.next_run_at || 0));
  const [lastScheduledAt, setLastScheduledAt] = useState<number>(
    Number(source.last_scheduled_at || 0),
  );
  const [preview, setPreview] = useState<CronPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [saving, setSaving] = useState(false);

  // Sync local state when selected source changes and hydrate stored Cron fields from backend.
  useEffect(() => {
    const nextExpr = source.schedule_cron?.trim() || "0 8 * * *";
    const nextTz = source.schedule_tz?.trim() || browserTz || "UTC";
    setEnabled(Boolean(source.schedule_enabled));
    setCronExpr(nextExpr);
    setPreset(detectPreset(nextExpr));
    setTzName(nextTz);
    setNextRunAt(Number(source.next_run_at || 0));
    setLastScheduledAt(Number(source.last_scheduled_at || 0));

    const ctrl = new AbortController();
    getSourceCron(source.id, ctrl.signal)
      .then((res) => {
        if (ctrl.signal.aborted || !res?.cron) return;
        const c = res.cron;
        setEnabled(Boolean(c.enabled));
        if (c.cron_expr) {
          setCronExpr(c.cron_expr);
          setPreset(detectPreset(c.cron_expr));
        }
        if (c.tz_name) setTzName(c.tz_name);
        setNextRunAt(Number(c.next_run_at || 0));
        setLastScheduledAt(Number(c.last_scheduled_at || 0));
      })
      .catch(() => {
        /* ignore abort or offline fallback */
      });
    return () => ctrl.abort();
  }, [source.id, source.schedule_cron, source.schedule_tz, source.schedule_enabled, source.next_run_at, source.last_scheduled_at, browserTz]);

  // Debounced live preview of next 5 runs.
  useEffect(() => {
    const trimmed = cronExpr.trim();
    if (!trimmed) {
      setPreview(null);
      setPreviewLoading(false);
      return;
    }
    let cancelled = false;
    setPreviewLoading(true);
    const timer = window.setTimeout(() => {
      previewSourceCron(trimmed, tzName, 5)
        .then((res) => {
          if (!cancelled) setPreview(res);
        })
        .catch((err) => {
          if (!cancelled) {
            setPreview({
              valid: false,
              normalized: "",
              description: "",
              next_runs: [],
              error: err instanceof Error ? err.message : String(err),
            });
          }
        })
        .finally(() => {
          if (!cancelled) setPreviewLoading(false);
        });
    }, 240);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [cronExpr, tzName]);

  const handleSelectPreset = (key: PresetKey) => {
    setPreset(key);
    if (key !== "custom") {
      setCronExpr(PRESET_EXPR[key]);
    }
  };

  const handleCronInput = (value: string) => {
    setCronExpr(value);
    setPreset(detectPreset(value));
  };

  const handleSave = async () => {
    const trimmed = cronExpr.trim();
    if (enabled && (!trimmed || (preview && !preview.valid))) {
      toast(
        bilingual("请输入有效的 5 字段 Cron 表达式", "Enter a valid 5-field Cron expression"),
        true,
      );
      return;
    }
    setSaving(true);
    try {
      const res = await updateSourceCron(source.id, {
        enabled,
        cron_expr: trimmed,
        tz_name: tzName || "UTC",
        params,
      });
      setNextRunAt(Number(res.source?.next_run_at || 0));
      setLastScheduledAt(Number(res.source?.last_scheduled_at || 0));
      toast(
        enabled
          ? bilingual("Cron 定时调度已保存并启用", "Cron schedule saved and enabled")
          : bilingual("Cron 定时调度已关闭", "Cron schedule disabled"),
      );
      onUpdated?.(res.source);
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("保存 Cron 调度失败", "Failed to save Cron schedule"),
        true,
      );
    } finally {
      setSaving(false);
    }
  };

  const presetItems: Array<{ key: PresetKey; label: string }> = [
    { key: "every_15m", label: bilingual("每 15 分钟", "Every 15m") },
    { key: "hourly", label: bilingual("每小时", "Hourly") },
    { key: "daily_08", label: bilingual("每天 08:00", "Daily 08:00") },
    { key: "weekly_mon_09", label: bilingual("每周一 09:00", "Mon 09:00") },
    { key: "custom", label: bilingual("自定义 Cron", "Custom Cron") },
  ];

  const canSave = !saving && (!enabled || (Boolean(cronExpr.trim()) && (!preview || preview.valid)));

  return (
    <section
      className={cn(
        "jh-surface overflow-hidden rounded-[11px] border border-line bg-panel",
        className,
      )}
    >
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-[var(--jh-sidebar)]/55 px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <CalendarClock className="h-4 w-4 shrink-0 text-[var(--jh-brand)]" />
          <span className="truncate text-[12.5px] font-semibold text-tx">
            {bilingual("Cron 定时调度", "Cron Schedule")}
          </span>
          <Pill tone={enabled ? "ok" : "idle"}>
            {enabled ? bilingual("已启用", "Enabled") : bilingual("已关闭", "Disabled")}
          </Pill>
        </div>
        <div className="flex items-center gap-2.5">
          <label className="inline-flex cursor-pointer items-center gap-2 text-[11.5px] text-tx2">
            <span>{bilingual("启用自动调度", "Enable schedule")}</span>
            <Switch
              on={enabled}
              onToggle={() => setEnabled((v) => !v)}
              label={bilingual("启用 Cron 定时调度", "Enable Cron schedule")}
            />
          </label>
          <Button variant="primary" size="sm" onClick={handleSave} disabled={!canSave}>
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            {bilingual("保存调度", "Save Schedule")}
          </Button>
        </div>
      </header>

      <div className="space-y-3 p-3.5">
        {/* Quick Presets */}
        <div className="space-y-1.5">
          <div className="text-[11px] font-medium text-tx3">
            {bilingual("快捷预设", "Quick Presets")}
          </div>
          <div className="flex flex-wrap gap-1.5">
            {presetItems.map((item) => {
              const active = preset === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => handleSelectPreset(item.key)}
                  aria-pressed={active}
                  className={cn(
                    "h-[26px] rounded-md border px-2.5 text-[11px] font-medium transition-colors",
                    active
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                      : "border-line bg-panel2/50 text-tx2 hover:border-[var(--jh-brand-line)] hover:text-tx",
                  )}
                >
                  {item.label}
                </button>
              );
            })}
          </div>
        </div>

        {/* 5-Field Cron Expression + Timezone */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_210px]">
          <div className="space-y-1">
            <div className="flex items-center justify-between gap-2">
              <label className="text-[11px] font-medium text-tx2">
                {bilingual("Cron 表达式（5 字段）", "Cron Expression (5 fields)")}
              </label>
              <span className="font-mono text-[10px] text-tx3">
                {bilingual("分 时 日 月 周", "min hour dom mon dow")}
              </span>
            </div>
            <Input
              value={cronExpr}
              onChange={(e) => handleCronInput(e.target.value)}
              placeholder="0 8 * * *"
              className="font-mono"
              aria-label={bilingual("Cron 表达式", "Cron expression")}
            />
          </div>

          <div className="space-y-1">
            <label className="text-[11px] font-medium text-tx2">
              {bilingual("时区", "Timezone")}
            </label>
            <Select
              value={tzName}
              onChange={setTzName}
              options={tzOptions}
              searchable
              ariaLabel={bilingual("调度时区", "Schedule timezone")}
            />
          </div>
        </div>

        {/* Live Next-5 Runs Preview */}
        <div className="rounded-lg border border-line bg-[var(--jh-canvas)]/70 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-tx">
              <Clock className="h-3.5 w-3.5 text-tx3" />
              <span>{bilingual("未来 5 次触发预览", "Next 5 Scheduled Runs")}</span>
            </div>
            {previewLoading ? (
              <span className="inline-flex items-center gap-1 text-[11px] text-tx3">
                <Loader2 className="h-3 w-3 animate-spin" />
                {bilingual("解析中…", "Validating…")}
              </span>
            ) : preview?.valid ? (
              <span className="inline-flex items-center gap-1 text-[11px] text-teal">
                <Check className="h-3.5 w-3.5" />
                {preview.description || preview.normalized}
              </span>
            ) : preview && !preview.valid ? (
              <span className="inline-flex items-center gap-1 text-[11px] text-danger">
                <AlertTriangle className="h-3.5 w-3.5" />
                {preview.error || bilingual("表达式无效", "Invalid expression")}
              </span>
            ) : null}
          </div>

          {preview?.valid && preview.next_runs.length > 0 ? (
            <ol className="mt-2 grid grid-cols-1 gap-1 sm:grid-cols-2">
              {preview.next_runs.map((ts, idx) => (
                <li
                  key={`${ts}-${idx}`}
                  className="flex items-center justify-between gap-2 rounded-md border border-line/70 bg-panel/70 px-2.5 py-1 text-[11px]"
                >
                  <span className="font-mono text-tx">
                    <span className="mr-1.5 text-tx3">#{idx + 1}</span>
                    {formatRunTimestamp(ts, tzName)}
                  </span>
                  <span className="shrink-0 text-[10.5px] text-tx3">{fmtRelative(ts)}</span>
                </li>
              ))}
            </ol>
          ) : !previewLoading && (!preview || !preview.valid) ? (
            <p className="mt-1.5 text-[11px] text-tx3">
              {bilingual(
                "支持标准 5 字段语法（*、*/n、a-b、a-b/n、a,b,c）以及 @hourly、@daily、@weekly、@monthly、@every_15m、@every_30m。",
                "Supports standard 5-field syntax (*, */n, a-b, a-b/n, a,b,c) and presets @hourly, @daily, @weekly, @monthly, @every_15m, @every_30m.",
              )}
            </p>
          ) : null}
        </div>

        {/* Persisted Status Footer */}
        {(nextRunAt > 0 || lastScheduledAt > 0) && (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-tx3">
            {nextRunAt > 0 && (
              <span>
                {bilingual("下次触发：", "Next trigger: ")}
                <span className="font-mono text-tx2">
                  {formatRunTimestamp(nextRunAt, tzName)}
                </span>{" "}
                ({fmtRelative(nextRunAt)})
              </span>
            )}
            {lastScheduledAt > 0 && (
              <span>
                {bilingual("上次触发：", "Last triggered: ")}
                <span className="text-tx2">{fmtRelative(lastScheduledAt)}</span>
              </span>
            )}
          </div>
        )}
      </div>
    </section>
  );
}

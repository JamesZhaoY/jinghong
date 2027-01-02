import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  Download,
  FileSpreadsheet,
  Globe,
  KeyRound,
  Layers,
  Loader2,
  Mail,
  Play,
  RefreshCw,
  RotateCcw,
  Square,
  Upload,
} from "lucide-react";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { get, listOf } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import type { SourceScript } from "@/lib/types";
import { toast } from "@/stores/toast";
import {
  Button,
  EmptyState,
  Input,
  Pill,
  Segment,
  Select,
  Switch,
  Textarea,
} from "@/components/ui/primitives";
import { cn } from "@/components/ui/cn";
import {
  cancelSourceBatchJob,
  createSourceBatchJob,
  exportSourceBatchJobCsv,
  getSourceBatchJob,
  listSourceBatchJobs,
  parseCsvParamsText,
  retryFailedSourceBatchJob,
  type SourceBatchItem,
  type SourceBatchJob,
} from "./sourceJobsApi";

export interface SourceBatchPanelProps {
  source: SourceScript;
  baseParams?: Record<string, unknown>;
  className?: string;
}

interface MailTagOption {
  id: string;
  name: string;
}

type BatchInputMode = "mail_pool" | "csv";

function jobStatusTone(status: string): "ok" | "warn" | "err" | "idle" | "accent" {
  switch (status) {
    case "completed":
      return "ok";
    case "partial":
      return "warn";
    case "failed":
      return "err";
    case "running":
      return "accent";
    default:
      return "idle";
  }
}

function itemStatusTone(status: string): "ok" | "warn" | "err" | "idle" | "accent" {
  switch (status) {
    case "succeeded":
      return "ok";
    case "failed":
      return "err";
    case "running":
      return "accent";
    case "cancelled":
      return "warn";
    default:
      return "idle";
  }
}

function statusLabel(status: string): string {
  switch (status) {
    case "queued":
      return bilingual("排队中", "Queued");
    case "pending":
      return bilingual("等待中", "Pending");
    case "running":
      return bilingual("执行中", "Running");
    case "completed":
      return bilingual("全部完成", "Completed");
    case "succeeded":
      return bilingual("成功", "Succeeded");
    case "partial":
      return bilingual("部分成功", "Partial");
    case "failed":
      return bilingual("失败", "Failed");
    case "cancelled":
      return bilingual("已取消", "Cancelled");
    default:
      return status;
  }
}

function formatDurationMs(ms: number): string {
  if (!ms || ms <= 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function summarizeItemOutputs(outputs: unknown[]): string {
  if (!outputs || outputs.length === 0) return "";
  return outputs
    .slice(0, 3)
    .map((o) => (typeof o === "object" && o !== null ? JSON.stringify(o) : String(o)))
    .join(" · ");
}

export function SourceBatchPanel({
  source,
  baseParams,
  className,
}: SourceBatchPanelProps) {
  useLocaleKey();

  const [mode, setMode] = useState<BatchInputMode>("mail_pool");

  // Mailbox pool auto-select controls
  const [mailCount, setMailCount] = useState<number>(5);
  const [mailTag, setMailTag] = useState<string>("");
  const [mailProvider, setMailProvider] = useState<string>(
    source.default_mail_provider || "any",
  );
  const [excludeSite, setExcludeSite] = useState<boolean>(true);
  const [targetSite, setTargetSite] = useState<string>(source.site || "");
  const [availableTags, setAvailableTags] = useState<MailTagOption[]>([]);

  // CSV / manual rows controls
  const [csvText, setCsvText] = useState<string>("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Shared execution options
  const [concurrency, setConcurrency] = useState<number>(3);
  const [useProxy, setUseProxy] = useState<boolean>(Boolean(source.default_use_proxy));
  const [proxyRegion, setProxyRegion] = useState<string>(
    source.default_proxy_region || "any",
  );
  const [autoSaveVault, setAutoSaveVault] = useState<boolean>(false);

  // Jobs list & expanded detail
  const [jobs, setJobs] = useState<SourceBatchJob[]>([]);
  const [loadingJobs, setLoadingJobs] = useState(false);
  const [starting, setStarting] = useState(false);
  const [expandedJobId, setExpandedJobId] = useState<string>("");
  const [itemsByJob, setItemsByJob] = useState<Record<string, SourceBatchItem[]>>({});
  const [loadingItemsJobId, setLoadingItemsJobId] = useState<string>("");
  const [busyJobId, setBusyJobId] = useState<string>("");

  // Reset source-specific defaults when switching selected script.
  useEffect(() => {
    setMailProvider(source.default_mail_provider || "any");
    setTargetSite(source.site || "");
    setUseProxy(Boolean(source.default_use_proxy));
    setProxyRegion(source.default_proxy_region || "any");
    setExpandedJobId("");
  }, [
    source.id,
    source.site,
    source.default_mail_provider,
    source.default_use_proxy,
    source.default_proxy_region,
  ]);

  // Load mailbox tags once for tag dropdown.
  useEffect(() => {
    const ctrl = new AbortController();
    get<unknown>("/api/mail/tags", ctrl.signal)
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const rows = listOf<MailTagOption>(res, ["tags", "items"]);
        setAvailableTags(
          rows.filter((t) => Boolean(t?.id && t?.name)),
        );
      })
      .catch(() => {
        /* tag dropdown gracefully falls back to text input */
      });
    return () => ctrl.abort();
  }, []);

  const parsedCsvRows = useMemo(() => parseCsvParamsText(csvText), [csvText]);
  const previewColumns = useMemo(() => {
    if (parsedCsvRows.length === 0) return [];
    return Object.keys(parsedCsvRows[0]).slice(0, 6);
  }, [parsedCsvRows]);

  const loadJobs = useCallback(
    async (silent = false) => {
      if (!silent) setLoadingJobs(true);
      try {
        const res = await listSourceBatchJobs(source.id, 30);
        setJobs(res.jobs || []);
      } catch (err) {
        if (!silent) {
          toast(
            err instanceof Error
              ? err.message
              : bilingual("加载批量作业列表失败", "Failed to load batch jobs"),
            true,
          );
        }
      } finally {
        if (!silent) setLoadingJobs(false);
      }
    },
    [source.id],
  );

  const loadJobItems = useCallback(async (jobId: string, silent = false) => {
    if (!silent) setLoadingItemsJobId(jobId);
    try {
      const res = await getSourceBatchJob(jobId);
      setItemsByJob((prev) => ({ ...prev, [jobId]: res.items || [] }));
      setJobs((prev) => prev.map((j) => (j.id === jobId ? res.job : j)));
    } catch (err) {
      if (!silent) {
        toast(
          err instanceof Error
            ? err.message
            : bilingual("加载作业明细失败", "Failed to load job items"),
          true,
        );
      }
    } finally {
      if (!silent) setLoadingItemsJobId((cur) => (cur === jobId ? "" : cur));
    }
  }, []);

  useEffect(() => {
    void loadJobs(false);
  }, [loadJobs]);

  const hasActiveJobs = useMemo(
    () => jobs.some((j) => j.status === "queued" || j.status === "running"),
    [jobs],
  );

  // Auto-poll while any job is queued or running.
  useEffect(() => {
    if (!hasActiveJobs) return;
    const id = window.setInterval(() => {
      if (document.hidden) return;
      void loadJobs(true);
      if (expandedJobId) {
        void loadJobItems(expandedJobId, true);
      }
    }, 2500);
    return () => window.clearInterval(id);
  }, [hasActiveJobs, expandedJobId, loadJobs, loadJobItems]);

  const handleCsvUpload = async (file: File | undefined) => {
    if (!file) return;
    try {
      const text = await file.text();
      setCsvText(text);
      const count = parseCsvParamsText(text).length;
      toast(
        bilingual(
          `已载入 ${file.name}（解析 ${count} 行）`,
          `Loaded ${file.name} (${count} rows parsed)`,
        ),
      );
    } catch {
      toast(bilingual("读取 CSV 文件失败", "Failed to read CSV file"), true);
    }
  };

  const handleStartBatch = async () => {
    const safeConcurrency = Math.max(1, Math.min(16, Math.round(concurrency || 1)));
    setStarting(true);
    try {
      const payload =
        mode === "mail_pool"
          ? {
              concurrency: safeConcurrency,
              mail_auto_select: {
                count: Math.max(1, Math.min(200, Math.round(mailCount || 1))),
                tag: mailTag.trim(),
                provider: mailProvider || "any",
                exclude_site: excludeSite ? (targetSite.trim() || true) : false,
                site: targetSite.trim(),
              },
              base_params: baseParams,
              use_proxy: useProxy,
              proxy_region: proxyRegion.trim() || "any",
              use_mail: true,
              mail_provider: mailProvider || "any",
              auto_save_vault: autoSaveVault,
            }
          : {
              concurrency: safeConcurrency,
              items: parsedCsvRows.slice(0, 200).map((row, idx) => ({
                label: row.label || row.email || row.username || `#${idx + 1}`,
                mail_email: row.email || "",
                params: row,
              })),
              base_params: baseParams,
              use_proxy: useProxy,
              proxy_region: proxyRegion.trim() || "any",
              use_mail: Boolean(source.default_use_mail),
              mail_provider: mailProvider || "any",
              auto_save_vault: autoSaveVault,
            };

      const res = await createSourceBatchJob(source.id, payload);
      const created = res.job;
      setJobs((prev) => [created, ...prev.filter((j) => j.id !== created.id)]);
      setExpandedJobId(created.id);
      void loadJobItems(created.id, false);
      toast(
        bilingual(
          `批量作业已启动（共 ${created.total_items} 项，并发 ${created.concurrency}）`,
          `Batch job started (${created.total_items} items, concurrency ${created.concurrency})`,
        ),
      );
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("启动批量作业失败", "Failed to start batch job"),
        true,
      );
    } finally {
      setStarting(false);
    }
  };

  const handleToggleExpand = (jobId: string) => {
    if (expandedJobId === jobId) {
      setExpandedJobId("");
      return;
    }
    setExpandedJobId(jobId);
    void loadJobItems(jobId, false);
  };

  const handleCancelJob = async (jobId: string) => {
    setBusyJobId(jobId);
    try {
      const res = await cancelSourceBatchJob(jobId);
      setJobs((prev) => prev.map((j) => (j.id === jobId ? res.job : j)));
      if (expandedJobId === jobId) {
        void loadJobItems(jobId, true);
      }
      toast(bilingual("已取消批量作业", "Batch job cancelled"));
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("取消作业失败", "Failed to cancel job"),
        true,
      );
    } finally {
      setBusyJobId("");
    }
  };

  const handleRetryFailed = async (jobId: string) => {
    setBusyJobId(jobId);
    try {
      const res = await retryFailedSourceBatchJob(jobId);
      const retryJob = res.job;
      setJobs((prev) => [retryJob, ...prev.filter((j) => j.id !== retryJob.id)]);
      setExpandedJobId(retryJob.id);
      void loadJobItems(retryJob.id, false);
      toast(
        bilingual(
          `已创建失败重试作业（共 ${retryJob.total_items} 项）`,
          `Retry job started (${retryJob.total_items} failed items)`,
        ),
      );
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("重试失败项出错", "Failed to retry failed items"),
        true,
      );
    } finally {
      setBusyJobId("");
    }
  };

  const handleExportCsv = async (jobId: string) => {
    setBusyJobId(jobId);
    try {
      const { blob, filename } = await exportSourceBatchJobCsv(jobId);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast(bilingual(`已导出 ${filename}`, `Exported ${filename}`));
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("导出 CSV 失败", "Failed to export CSV"),
        true,
      );
    } finally {
      setBusyJobId("");
    }
  };

  const providerOptions = useMemo(
    () => [
      { value: "any", label: bilingual("全部供应商", "Any Provider") },
      { value: "microsoft", label: "Microsoft / Outlook" },
      { value: "icloud", label: "iCloud" },
      { value: "domain", label: bilingual("自定义域名", "Custom Domain") },
    ],
    [],
  );

  const regionOptions = useMemo(
    () => [
      { value: "any", label: bilingual("任意地区 (any)", "Any region (any)") },
      { value: "us", label: "US" },
      { value: "jp", label: "JP" },
      { value: "sg", label: "SG" },
      { value: "hk", label: "HK" },
      { value: "tw", label: "TW" },
      { value: "gb", label: "GB" },
      { value: "de", label: "DE" },
    ],
    [],
  );

  const tagOptions = useMemo(
    () => [
      { value: "", label: bilingual("不限标签", "All Tags") },
      ...availableTags.map((t) => ({ value: t.id, label: t.name })),
    ],
    [availableTags],
  );

  const canLaunch =
    !starting &&
    (mode === "mail_pool"
      ? mailCount >= 1 && mailCount <= 200
      : parsedCsvRows.length > 0 && parsedCsvRows.length <= 200);

  return (
    <div className={cn("space-y-3", className)}>
      {/* Batch Configuration Card */}
      <section className="jh-surface overflow-hidden rounded-[11px] border border-line bg-panel">
        <header className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-[var(--jh-sidebar)]/55 px-3.5 py-2.5">
          <div className="flex min-w-0 items-center gap-2">
            <Layers className="h-4 w-4 shrink-0 text-[var(--jh-brand)]" />
            <span className="truncate text-[12.5px] font-semibold text-tx">
              {bilingual("批量并发作业", "Batch Concurrent Jobs")}
            </span>
            <Pill tone="idle">
              {bilingual("上限 200 项 · 1–16 并发", "Max 200 · 1–16 Workers")}
            </Pill>
          </div>
          <Segment<BatchInputMode>
            value={mode}
            onChange={setMode}
            options={[
              {
                value: "mail_pool",
                label: bilingual("邮箱池自动分配", "Auto-pick Mailbox Pool"),
              },
              {
                value: "csv",
                label: bilingual("CSV / 手动参数列表", "CSV & Manual Rows"),
              },
            ]}
          />
        </header>

        <div className="space-y-3.5 p-3.5">
          {mode === "mail_pool" ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <div className="space-y-1">
                <label className="flex items-center gap-1 text-[11px] font-medium text-tx2">
                  <Mail className="h-3 w-3 text-tx3" />
                  {bilingual("分配数量（1–200）", "Mailbox Count (1–200)")}
                </label>
                <Input
                  type="number"
                  min={1}
                  max={200}
                  value={mailCount}
                  onChange={(e) =>
                    setMailCount(Math.max(1, Math.min(200, Number(e.target.value) || 1)))
                  }
                />
              </div>

              <div className="space-y-1">
                <label className="text-[11px] font-medium text-tx2">
                  {bilingual("邮箱标签筛选", "Tag Filter")}
                </label>
                {availableTags.length > 0 ? (
                  <Select
                    value={mailTag}
                    onChange={setMailTag}
                    options={tagOptions}
                    searchable
                    ariaLabel={bilingual("邮箱标签筛选", "Mailbox tag filter")}
                  />
                ) : (
                  <Input
                    value={mailTag}
                    onChange={(e) => setMailTag(e.target.value)}
                    placeholder={bilingual("可选：标签名或 ID", "Optional tag name or ID")}
                  />
                )}
              </div>

              <div className="space-y-1">
                <label className="text-[11px] font-medium text-tx2">
                  {bilingual("邮箱通道 / 供应商", "Mail Provider")}
                </label>
                <Select
                  value={mailProvider}
                  onChange={setMailProvider}
                  options={providerOptions}
                  ariaLabel={bilingual("邮箱供应商", "Mail provider")}
                />
              </div>

              <div className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <label className="text-[11px] font-medium text-tx2">
                    {bilingual("排除已注册站点", "Exclude Used for Site")}
                  </label>
                  <Switch
                    on={excludeSite}
                    onToggle={() => setExcludeSite((v) => !v)}
                    label={bilingual("排除已在该站点注册的邮箱", "Exclude mailboxes already registered for site")}
                  />
                </div>
                <Input
                  value={targetSite}
                  disabled={!excludeSite}
                  onChange={(e) => setTargetSite(e.target.value)}
                  placeholder="example.com"
                />
              </div>
            </div>
          ) : (
            <div className="space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-[11.5px] text-tx2">
                  <FileSpreadsheet className="h-3.5 w-3.5 text-tx3" />
                  <span>
                    {bilingual(
                      "首行为参数列名（CSV），每行对应一个子任务",
                      "First line is CSV header matching script params; each row runs one task",
                    )}
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  <Pill tone={parsedCsvRows.length > 200 ? "err" : parsedCsvRows.length > 0 ? "ok" : "idle"}>
                    {bilingual(
                      `已解析 ${parsedCsvRows.length} 行`,
                      `${parsedCsvRows.length} rows parsed`,
                    )}
                  </Pill>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept=".csv,.txt,text/csv"
                    className="hidden"
                    onChange={(e) => {
                      void handleCsvUpload(e.target.files?.[0]);
                      e.target.value = "";
                    }}
                  />
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <Upload className="h-3.5 w-3.5" />
                    {bilingual("上传 CSV", "Upload CSV")}
                  </Button>
                </div>
              </div>

              <Textarea
                rows={5}
                value={csvText}
                onChange={(e) => setCsvText(e.target.value)}
                className="font-mono text-[11.5px]"
                placeholder={"email,username,note\nalice@example.com,alice_01,batch-a\nbob@example.com,bob_02,batch-b"}
              />

              {parsedCsvRows.length > 200 && (
                <p className="text-[11px] text-danger">
                  {bilingual(
                    "单次批量作业最多支持 200 行，请拆分为多个批次。",
                    "Maximum 200 rows per batch job; please split into smaller batches.",
                  )}
                </p>
              )}

              {parsedCsvRows.length > 0 && previewColumns.length > 0 && (
                <div className="overflow-x-auto rounded-lg border border-line bg-[var(--jh-canvas)]/60">
                  <table className="w-full border-collapse text-left text-[11px]">
                    <thead>
                      <tr className="border-b border-line bg-panel2/50 text-tx3">
                        <th className="px-2.5 py-1.5 font-medium">#</th>
                        {previewColumns.map((col) => (
                          <th key={col} className="px-2.5 py-1.5 font-mono font-medium">
                            {col}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {parsedCsvRows.slice(0, 5).map((row, idx) => (
                        <tr key={idx} className="border-b border-line/50 last:border-b-0">
                          <td className="px-2.5 py-1 font-mono text-tx3">{idx + 1}</td>
                          {previewColumns.map((col) => (
                            <td
                              key={col}
                              className="max-w-[180px] truncate px-2.5 py-1 font-mono text-tx2"
                              title={row[col]}
                            >
                              {row[col] || "—"}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {parsedCsvRows.length > 5 && (
                    <div className="border-t border-line/60 px-2.5 py-1 text-[10.5px] text-tx3">
                      {bilingual(
                        `仅预览前 5 行，共 ${parsedCsvRows.length} 行待执行`,
                        `Showing first 5 of ${parsedCsvRows.length} rows`,
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Shared Runtime Controls + Start CTA */}
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line/80 pt-3">
            <div className="flex flex-wrap items-center gap-4">
              {/* Concurrency Slider + Numeric Input */}
              <div className="flex items-center gap-2">
                <span className="text-[11.5px] font-medium text-tx2">
                  {bilingual("并发数", "Concurrency")}
                </span>
                <input
                  type="range"
                  min={1}
                  max={16}
                  value={concurrency}
                  onChange={(e) => setConcurrency(Number(e.target.value) || 1)}
                  className="h-1.5 w-24 accent-[var(--jh-brand)]"
                  aria-label={bilingual("并发数滑块", "Concurrency slider")}
                />
                <Input
                  type="number"
                  min={1}
                  max={16}
                  value={concurrency}
                  onChange={(e) =>
                    setConcurrency(Math.max(1, Math.min(16, Number(e.target.value) || 1)))
                  }
                  className="w-14 text-center font-mono"
                  aria-label={bilingual("并发数输入", "Concurrency number")}
                />
              </div>

              {/* Proxy Toggle + Region */}
              <div className="flex items-center gap-2">
                <Globe className="h-3.5 w-3.5 text-tx3" />
                <span className="text-[11.5px] text-tx2">
                  {bilingual("系统代理", "Proxy")}
                </span>
                <Switch
                  on={useProxy}
                  onToggle={() => setUseProxy((v) => !v)}
                  label={bilingual("使用系统代理池", "Use system proxy pool")}
                />
                {useProxy && (
                  <div className="w-[130px]">
                    <Select
                      size="sm"
                      value={proxyRegion}
                      onChange={setProxyRegion}
                      options={regionOptions}
                      ariaLabel={bilingual("代理地区", "Proxy region")}
                    />
                  </div>
                )}
              </div>

              {/* Auto-save Vault */}
              <label className="inline-flex cursor-pointer items-center gap-2 text-[11.5px] text-tx2">
                <KeyRound className="h-3.5 w-3.5 text-tx3" />
                <span>{bilingual("自动存入保险库", "Auto-save Vault")}</span>
                <Switch
                  on={autoSaveVault}
                  onToggle={() => setAutoSaveVault((v) => !v)}
                  label={bilingual("自动存入保险库", "Auto-save to vault")}
                />
              </label>
            </div>

            <Button
              variant="primary"
              onClick={handleStartBatch}
              disabled={!canLaunch}
            >
              {starting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Play className="h-3.5 w-3.5" />
              )}
              {bilingual("启动批量作业", "Start Batch")}
            </Button>
          </div>
        </div>
      </section>

      {/* Active & Recent Jobs List */}
      <section className="jh-surface overflow-hidden rounded-[11px] border border-line bg-panel">
        <header className="flex items-center justify-between gap-2 border-b border-line bg-[var(--jh-sidebar)]/55 px-3.5 py-2">
          <div className="flex items-center gap-2 text-[12px] font-semibold text-tx">
            <span>{bilingual("批量作业记录", "Batch Job History")}</span>
            <Pill tone={hasActiveJobs ? "accent" : "idle"}>{jobs.length}</Pill>
          </div>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => void loadJobs(false)}
            disabled={loadingJobs}
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loadingJobs && "animate-spin")} />
            {bilingual("刷新", "Refresh")}
          </Button>
        </header>

        <div className="divide-y divide-line">
          {jobs.length === 0 ? (
            <div className="p-6">
              <EmptyState
                compact
                icon={Layers}
                title={bilingual("暂无批量作业", "No batch jobs yet")}
                desc={bilingual(
                  "配置邮箱池自动分配或粘贴 CSV 参数行，即可一键并发执行该脚本。",
                  "Configure mailbox auto-selection or paste CSV rows above to run concurrent batch executions.",
                )}
              />
            </div>
          ) : (
            jobs.map((job) => {
              const isExpanded = expandedJobId === job.id;
              const isActive = job.status === "queued" || job.status === "running";
              const total = Math.max(1, job.total_items);
              const succPct = Math.round((job.succeeded_items / total) * 100);
              const failPct = Math.round((job.failed_items / total) * 100);
              const cancelPct = Math.round((job.cancelled_items / total) * 100);
              const remaining = Math.max(0, job.total_items - job.completed_items);
              const retryableCount = job.failed_items + job.cancelled_items;
              const items = itemsByJob[job.id] || [];
              const isBusy = busyJobId === job.id;

              return (
                <div key={job.id} className="p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <button
                      type="button"
                      onClick={() => handleToggleExpand(job.id)}
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                    >
                      {isExpanded ? (
                        <ChevronDown className="h-4 w-4 shrink-0 text-tx3" />
                      ) : (
                        <ChevronRight className="h-4 w-4 shrink-0 text-tx3" />
                      )}
                      <Pill tone={jobStatusTone(job.status)}>
                        {isActive && <Loader2 className="h-3 w-3 animate-spin" />}
                        {statusLabel(job.status)}
                      </Pill>
                      <span className="truncate font-mono text-[11.5px] font-medium text-tx">
                        {job.id}
                      </span>
                      <span className="text-[11px] text-tx3">
                        ×{job.concurrency}
                      </span>
                      <span className="text-[11px] text-tx3">
                        {fmtRelative(job.created_at)}
                      </span>
                    </button>

                    <div className="flex flex-wrap items-center gap-1.5">
                      {isActive && (
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={isBusy}
                          onClick={() => void handleCancelJob(job.id)}
                        >
                          <Square className="h-3 w-3" />
                          {bilingual("取消", "Cancel")}
                        </Button>
                      )}
                      {!isActive && retryableCount > 0 && (
                        <Button
                          size="sm"
                          variant="amber"
                          disabled={isBusy}
                          onClick={() => void handleRetryFailed(job.id)}
                        >
                          <RotateCcw className="h-3 w-3" />
                          {bilingual(`仅重试失败项 (${retryableCount})`, `Retry Failed (${retryableCount})`)}
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={isBusy}
                        onClick={() => void handleExportCsv(job.id)}
                      >
                        <Download className="h-3 w-3" />
                        {bilingual("导出 CSV", "Export CSV")}
                      </Button>
                    </div>
                  </div>

                  {/* Multi-Segment Progress Bar + Counters */}
                  <div className="mt-2.5 space-y-1.5 pl-6">
                    <div className="flex h-2 w-full overflow-hidden rounded-full bg-panel2">
                      {succPct > 0 && (
                        <div
                          className="h-full bg-teal transition-all duration-300"
                          style={{ width: `${succPct}%` }}
                        />
                      )}
                      {failPct > 0 && (
                        <div
                          className="h-full bg-danger transition-all duration-300"
                          style={{ width: `${failPct}%` }}
                        />
                      )}
                      {cancelPct > 0 && (
                        <div
                          className="h-full bg-amber/75 transition-all duration-300"
                          style={{ width: `${cancelPct}%` }}
                        />
                      )}
                      {isActive && remaining > 0 && (
                        <div
                          className="h-full animate-pulse bg-[var(--jh-brand)]/45 transition-all duration-300"
                          style={{ width: `${Math.max(4, Math.round((remaining / total) * 100))}%` }}
                        />
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-tx3">
                      <span>
                        {bilingual("总计", "Total")}:{" "}
                        <strong className="font-mono text-tx">{job.total_items}</strong>
                      </span>
                      <span className="text-teal">
                        {bilingual("成功", "Succeeded")}:{" "}
                        <strong className="font-mono">{job.succeeded_items}</strong>
                      </span>
                      <span className={job.failed_items > 0 ? "text-danger" : ""}>
                        {bilingual("失败", "Failed")}:{" "}
                        <strong className="font-mono">{job.failed_items}</strong>
                      </span>
                      {job.cancelled_items > 0 && (
                        <span className="text-amber">
                          {bilingual("已取消", "Cancelled")}:{" "}
                          <strong className="font-mono">{job.cancelled_items}</strong>
                        </span>
                      )}
                      {remaining > 0 && (
                        <span>
                          {bilingual("剩余", "Remaining")}:{" "}
                          <strong className="font-mono text-tx2">{remaining}</strong>
                        </span>
                      )}
                    </div>
                  </div>

                  {/* Expandable Per-Item Table */}
                  {isExpanded && (
                    <div className="mt-3 pl-6">
                      {loadingItemsJobId === job.id && items.length === 0 ? (
                        <div className="flex items-center gap-2 py-4 text-[11.5px] text-tx3">
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          {bilingual("正在加载子任务明细…", "Loading item results…")}
                        </div>
                      ) : (
                        <div className="overflow-x-auto rounded-lg border border-line bg-[var(--jh-canvas)]/65">
                          <table className="w-full border-collapse text-left text-[11px]">
                            <thead>
                              <tr className="border-b border-line bg-panel2/60 text-tx3">
                                <th className="px-2.5 py-1.5 font-medium">#</th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("标识", "Label")}
                                </th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("邮箱", "Email")}
                                </th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("状态", "Status")}
                                </th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("退出码", "Exit")}
                                </th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("耗时", "Duration")}
                                </th>
                                <th className="px-2.5 py-1.5 font-medium">
                                  {bilingual("输出 / 错误", "Output / Error")}
                                </th>
                              </tr>
                            </thead>
                            <tbody className="divide-y divide-line/60">
                              {items.map((item) => {
                                const detailText =
                                  item.error_message ||
                                  summarizeItemOutputs(item.outputs);
                                return (
                                  <tr key={item.id} className="hover:bg-[var(--jh-hover)]/45">
                                    <td className="px-2.5 py-1.5 font-mono text-tx3">
                                      {item.idx + 1}
                                    </td>
                                    <td
                                      className="max-w-[160px] truncate px-2.5 py-1.5 font-medium text-tx"
                                      title={item.label}
                                    >
                                      {item.label || "—"}
                                    </td>
                                    <td
                                      className="max-w-[190px] truncate px-2.5 py-1.5 font-mono text-tx2"
                                      title={item.mail_email}
                                    >
                                      {item.mail_email || "—"}
                                    </td>
                                    <td className="px-2.5 py-1.5">
                                      <Pill tone={itemStatusTone(item.status)}>
                                        {item.status === "running" && (
                                          <Loader2 className="h-2.5 w-2.5 animate-spin" />
                                        )}
                                        {statusLabel(item.status)}
                                      </Pill>
                                    </td>
                                    <td className="px-2.5 py-1.5 font-mono text-tx2">
                                      {item.exit_code === null || item.exit_code === undefined
                                        ? "—"
                                        : item.exit_code}
                                    </td>
                                    <td className="px-2.5 py-1.5 font-mono text-tx3">
                                      {formatDurationMs(item.duration_ms)}
                                    </td>
                                    <td
                                      className={cn(
                                        "max-w-[260px] truncate px-2.5 py-1.5 font-mono",
                                        item.error_message ? "text-danger" : "text-tx2",
                                      )}
                                      title={detailText}
                                    >
                                      {detailText || "—"}
                                    </td>
                                  </tr>
                                );
                              })}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </section>
    </div>
  );
}

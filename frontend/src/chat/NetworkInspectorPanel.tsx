import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Code2,
  Copy,
  Globe,
  KeyRound,
  Loader2,
  Radio,
  RefreshCw,
  Search,
  ShieldCheck,
  Sparkles,
  Terminal,
  X,
} from "lucide-react";
import { ApiError } from "@/lib/api";
import { copyText, fmtBytes } from "@/lib/format";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { cn } from "@/components/ui/cn";
import { toast } from "@/stores/toast";
import {
  buildReversePrompt,
  exportNetworkSnippet,
  fetchLiveNetwork,
  fetchNetworkDetail,
  filterNetworkEntries,
  type NetworkEntryDetail,
  type NetworkEntrySummary,
  type NetworkMethodFilter,
  type NetworkSnippetFormat,
  type NetworkStatusBucket,
} from "./networkInspectorApi";

export interface NetworkInspectorPanelProps {
  runId: string;
  browserId?: string;
  onSendToComposer?: (prompt: string) => void;
}

type DetailTab = "headers" | "request" | "response";

const METHOD_OPTIONS: readonly NetworkMethodFilter[] = ["ALL", "GET", "POST", "PUT", "DELETE"];
const STATUS_OPTIONS: readonly NetworkStatusBucket[] = ["ALL", "2xx", "3xx", "4xx", "5xx"];
const AUTO_REFRESH_MS = 3000;

function methodBadgeClass(method: string): string {
  switch (method.toUpperCase()) {
    case "GET":
      return "border-teal/30 bg-teal/12 text-teal";
    case "POST":
      return "border-accent/35 bg-accent/14 text-accent";
    case "PUT":
    case "PATCH":
      return "border-amber/35 bg-amber/14 text-amber";
    case "DELETE":
      return "border-danger/35 bg-danger/14 text-danger";
    default:
      return "border-line bg-panel2 text-tx2";
  }
}

function statusBadgeClass(status: number): string {
  if (status >= 200 && status < 300) return "border-teal/30 bg-teal/12 text-teal";
  if (status >= 300 && status < 400) return "border-accent/35 bg-accent/14 text-accent";
  if (status >= 400 && status < 500) return "border-amber/35 bg-amber/14 text-amber";
  if (status >= 500) return "border-danger/35 bg-danger/14 text-danger";
  return "border-line bg-panel2 text-tx3";
}

function formatDurationMs(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

function formatPrettyBody(raw: string): string {
  const text = raw.trim();
  if (!text) return "";
  if (text.startsWith("{") || text.startsWith("[")) {
    try {
      return JSON.stringify(JSON.parse(text), null, 2);
    } catch {
      return raw;
    }
  }
  return raw;
}

function formatHeadersForCopy(detail: NetworkEntryDetail): string {
  const lines: string[] = [`${detail.method} ${detail.url}`, `Status: ${detail.status}`];
  const reqEntries = Object.entries(detail.request_headers);
  if (reqEntries.length) {
    lines.push("", "# Request Headers");
    for (const [k, v] of reqEntries) lines.push(`${k}: ${v}`);
  }
  const respEntries = Object.entries(detail.response_headers);
  if (respEntries.length) {
    lines.push("", "# Response Headers");
    for (const [k, v] of respEntries) lines.push(`${k}: ${v}`);
  }
  return lines.join("\n");
}

function isRedactedValue(val: string): boolean {
  return val.includes("<REDACTED>") || val.includes("{{vault:");
}

export function NetworkInspectorPanel({
  runId,
  browserId,
  onSendToComposer,
}: NetworkInspectorPanelProps) {
  useLocaleKey();

  const [queryInput, setQueryInput] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [methodFilter, setMethodFilter] = useState<NetworkMethodFilter>("ALL");
  const [statusBucket, setStatusBucket] = useState<NetworkStatusBucket>("ALL");
  const [skipStatic, setSkipStatic] = useState(true);
  const [autoRefresh, setAutoRefresh] = useState(true);

  const [active, setActive] = useState<boolean>(false);
  const [inactiveMessage, setInactiveMessage] = useState("");
  const [entries, setEntries] = useState<NetworkEntrySummary[]>([]);
  const [totalCaptured, setTotalCaptured] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const [detail, setDetail] = useState<NetworkEntryDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [detailTab, setDetailTab] = useState<DetailTab>("headers");

  const [actionBusy, setActionBusy] = useState<"" | "curl" | "httpx" | "reverse">("");
  const [copiedKey, setCopiedKey] = useState("");

  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const listAbortRef = useRef<AbortController | null>(null);
  const detailAbortRef = useRef<AbortController | null>(null);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(queryInput.trim()), 220);
    return () => clearTimeout(t);
  }, [queryInput]);

  useEffect(() => {
    setSelectedIndex(null);
    setDetail(null);
    setDetailError("");
    setEntries([]);
    setTotalCaptured(0);
    setActive(false);
    setInactiveMessage("");
    setError("");
  }, [runId, browserId]);

  useEffect(() => {
    return () => {
      listAbortRef.current?.abort();
      detailAbortRef.current?.abort();
      if (copyTimerRef.current !== undefined) clearTimeout(copyTimerRef.current);
    };
  }, []);

  const flashCopied = useCallback((key: string) => {
    setCopiedKey(key);
    if (copyTimerRef.current !== undefined) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => setCopiedKey(""), 1600);
  }, []);

  const loadList = useCallback(
    async (silent = false) => {
      if (!runId) return;
      listAbortRef.current?.abort();
      const ctrl = new AbortController();
      listAbortRef.current = ctrl;
      const seq = ++listSeqRef.current;

      if (!silent) setLoading(true);
      try {
        const res = await fetchLiveNetwork(
          {
            runId,
            browserId,
            q: debouncedQuery,
            method: methodFilter === "ALL" ? "" : methodFilter,
            skipStatic,
            limit: 120,
          },
          ctrl.signal,
        );
        if (seq !== listSeqRef.current) return;
        setActive(res.active);
        setInactiveMessage(res.message);
        setEntries(res.entries);
        setTotalCaptured(res.total_captured);
        setError("");
      } catch (err) {
        if (ctrl.signal.aborted || seq !== listSeqRef.current) return;
        const msg =
          err instanceof ApiError
            ? err.detail
            : bilingual("加载网络抓包失败", "Failed to load network traffic");
        setError(msg);
      } finally {
        if (seq === listSeqRef.current) setLoading(false);
      }
    },
    [runId, browserId, debouncedQuery, methodFilter, skipStatic],
  );

  useEffect(() => {
    void loadList(false);
  }, [loadList]);

  useEffect(() => {
    if (!runId || !autoRefresh) return;
    const tick = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void loadList(true);
    };
    const timer = setInterval(tick, AUTO_REFRESH_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) {
        void loadList(true);
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibility);
    }
    return () => {
      clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibility);
      }
    };
  }, [runId, autoRefresh, loadList]);

  const loadDetail = useCallback(
    async (entryIndex: number) => {
      if (!runId) return;
      detailAbortRef.current?.abort();
      const ctrl = new AbortController();
      detailAbortRef.current = ctrl;
      const seq = ++detailSeqRef.current;

      setSelectedIndex(entryIndex);
      setDetailLoading(true);
      setDetailError("");
      try {
        const res = await fetchNetworkDetail(
          { runId, browserId, entryIndex },
          ctrl.signal,
        );
        if (seq !== detailSeqRef.current) return;
        setDetail(res);
        if (!res) {
          setDetailError(bilingual("未找到该请求详情（可能已被新会话清理）", "Request detail not found"));
        }
      } catch (err) {
        if (ctrl.signal.aborted || seq !== detailSeqRef.current) return;
        setDetailError(
          err instanceof ApiError
            ? err.detail
            : bilingual("读取请求详情失败", "Failed to load request detail"),
        );
      } finally {
        if (seq === detailSeqRef.current) setDetailLoading(false);
      }
    },
    [runId, browserId],
  );

  const visibleEntries = useMemo(
    () =>
      filterNetworkEntries(entries, {
        statusBucket,
        method: methodFilter,
      }),
    [entries, statusBucket, methodFilter],
  );

  const handleCopySnippet = async (format: NetworkSnippetFormat) => {
    if (selectedIndex === null || actionBusy) return;
    setActionBusy(format);
    try {
      const res = await exportNetworkSnippet({
        runId,
        browserId,
        entryIndex: selectedIndex,
        format,
      });
      const ok = await copyText(res.snippet);
      if (ok) {
        flashCopied(format);
        toast(
          format === "curl"
            ? bilingual("已复制脱敏 cURL 命令", "Copied redacted cURL command")
            : bilingual("已复制脱敏 Python httpx 脚本", "Copied redacted Python httpx snippet"),
        );
      } else {
        toast(bilingual("复制失败，请检查剪贴板权限", "Copy failed — check clipboard permissions"), true);
      }
    } catch (err) {
      toast(
        err instanceof ApiError
          ? err.detail
          : bilingual("生成代码片段失败", "Failed to generate snippet"),
        true,
      );
    } finally {
      setActionBusy("");
    }
  };

  const handleReverseWithAgent = async () => {
    if (selectedIndex === null || actionBusy) return;
    setActionBusy("reverse");
    try {
      const res = await buildReversePrompt({
        runId,
        browserId,
        entryIndex: selectedIndex,
      });
      if (onSendToComposer) {
        onSendToComposer(res.prompt);
        toast(bilingual("已将逆向提示词填入输入框", "Reverse prompt inserted into composer"));
      } else {
        const ok = await copyText(res.prompt);
        if (ok) {
          flashCopied("reverse");
          toast(bilingual("已复制逆向分析提示词，可粘贴发给 Agent", "Copied reverse prompt — paste into chat"));
        } else {
          toast(bilingual("复制提示词失败", "Failed to copy reverse prompt"), true);
        }
      }
    } catch (err) {
      toast(
        err instanceof ApiError
          ? err.detail
          : bilingual("生成逆向提示词失败", "Failed to build reverse prompt"),
        true,
      );
    } finally {
      setActionBusy("");
    }
  };

  const handleCopyPlain = async (key: string, text: string, labelZh: string, labelEn: string) => {
    if (!text) return;
    const ok = await copyText(text);
    if (ok) {
      flashCopied(key);
      toast(bilingual(`已复制${labelZh}`, `Copied ${labelEn}`));
    } else {
      toast(bilingual("复制失败", "Copy failed"), true);
    }
  };

  const resetFilters = () => {
    setQueryInput("");
    setDebouncedQuery("");
    setMethodFilter("ALL");
    setStatusBucket("ALL");
    setSkipStatic(false);
  };

  if (!runId) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-6 text-center text-[11px] leading-relaxed text-tx3">
        {bilingual(
          "发起任务后，这里会实时展示浏览器网络抓包并支持一键逆向。",
          "Start a task to inspect live browser network traffic and reverse requests in one click.",
        )}
      </div>
    );
  }

  const reqBodyFormatted = detail ? formatPrettyBody(detail.request_body) : "";
  const respBodyFormatted = detail ? formatPrettyBody(detail.response_body) : "";

  return (
    <div
      className="flex min-h-0 min-w-0 flex-1 flex-col bg-bg"
      data-network-inspector
      data-network-run={runId}
    >
      {/* Compact DevTools-style Toolbar */}
      <section
        aria-label={bilingual("网络抓包筛选栏", "Network inspector filters")}
        className="shrink-0 space-y-1.5 border-b border-line bg-panel px-2.5 py-2"
      >
        <div className="flex items-center gap-1.5">
          <label className="flex min-h-[28px] min-w-0 flex-1 items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
            <Search size={12} strokeWidth={1.7} className="shrink-0" aria-hidden="true" />
            <input
              value={queryInput}
              onChange={(e) => setQueryInput(e.target.value)}
              placeholder={bilingual("筛选 URL / 路径 / 关键字", "Filter URL / path / keyword")}
              aria-label={bilingual("筛选网络请求", "Filter network requests")}
              className="min-w-0 flex-1 bg-transparent font-mono text-[11px] text-tx outline-none placeholder:font-sans placeholder:text-tx3"
            />
            {queryInput && (
              <button
                type="button"
                aria-label={bilingual("清除筛选词", "Clear search")}
                onClick={() => setQueryInput("")}
                className="grid h-5 w-5 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
              >
                <X size={11} strokeWidth={1.8} />
              </button>
            )}
          </label>

          <button
            type="button"
            aria-label={bilingual("立即刷新", "Refresh now")}
            title={bilingual("立即刷新", "Refresh now")}
            onClick={() => void loadList(false)}
            className="grid h-[28px] w-[28px] shrink-0 place-items-center rounded-md border border-line bg-panel2 text-tx3 transition-colors hover:border-accent/40 hover:text-tx"
          >
            <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : ""} />
          </button>

          <button
            type="button"
            aria-pressed={autoRefresh}
            title={bilingual("每 3 秒自动刷新（页面隐藏时暂停）", "Auto-refresh every 3s (paused when hidden)")}
            onClick={() => setAutoRefresh((v) => !v)}
            className={cn(
              "inline-flex h-[28px] shrink-0 items-center gap-1 rounded-md border px-2 text-[10.5px] font-medium transition-colors",
              autoRefresh
                ? "border-teal/40 bg-teal/12 text-teal"
                : "border-line bg-panel2 text-tx3 hover:text-tx",
            )}
          >
            <Radio size={11} className={autoRefresh && active ? "animate-pulse" : ""} />
            <span>{bilingual("实时", "Live")}</span>
          </button>
        </div>

        {/* Method & Status bucket filters */}
        <div className="flex flex-wrap items-center gap-1">
          <div
            role="group"
            aria-label={bilingual("请求方法筛选", "Filter by HTTP method")}
            className="inline-flex items-center rounded-md border border-line bg-panel2 p-0.5"
          >
            {METHOD_OPTIONS.map((m) => (
              <button
                key={m}
                type="button"
                aria-pressed={methodFilter === m}
                onClick={() => setMethodFilter(m)}
                className={cn(
                  "h-5 rounded px-1.5 font-mono text-[9.5px] font-medium transition-colors",
                  methodFilter === m
                    ? "bg-accent/18 text-accent"
                    : "text-tx3 hover:text-tx",
                )}
              >
                {m}
              </button>
            ))}
          </div>

          <div
            role="group"
            aria-label={bilingual("状态码筛选", "Filter by status code")}
            className="inline-flex items-center rounded-md border border-line bg-panel2 p-0.5"
          >
            {STATUS_OPTIONS.map((bucket) => (
              <button
                key={bucket}
                type="button"
                aria-pressed={statusBucket === bucket}
                onClick={() => setStatusBucket(bucket)}
                className={cn(
                  "h-5 rounded px-1.5 font-mono text-[9.5px] font-medium transition-colors",
                  statusBucket === bucket
                    ? "bg-accent/18 text-accent"
                    : "text-tx3 hover:text-tx",
                )}
              >
                {bucket}
              </button>
            ))}
          </div>
        </div>

        {/* Skip static toggle & status strip */}
        <div className="flex items-center justify-between gap-2 text-[10px]">
          <button
            type="button"
            aria-pressed={skipStatic}
            onClick={() => setSkipStatic((v) => !v)}
            className={cn(
              "inline-flex h-6 items-center gap-1.5 rounded border px-2 text-[10px] font-medium transition-colors",
              skipStatic
                ? "border-accent/40 bg-accent/12 text-accent"
                : "border-line bg-panel2 text-tx2 hover:text-tx",
            )}
          >
            <span
              className={cn(
                "h-1.5 w-1.5 rounded-full",
                skipStatic ? "bg-accent" : "bg-tx3/50",
              )}
            />
            <span>{bilingual("跳过静态资源", "Skip Static")}</span>
          </button>

          <div className="flex items-center gap-2 text-tx3">
            <span
              className="inline-flex items-center gap-1 text-teal"
              title={bilingual("敏感凭据与 Token 已在服务端严格脱敏", "Credentials and tokens are strictly redacted server-side")}
            >
              <ShieldCheck size={11} />
              <span>{bilingual("已脱敏", "Redacted")}</span>
            </span>
            <span className="rounded border border-line bg-bg/60 px-1.5 py-0.5 font-mono text-[9.5px]">
              {visibleEntries.length}/{totalCaptured}
            </span>
          </div>
        </div>
      </section>

      {error && (
        <div className="shrink-0 border-b border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[10.5px] text-danger">
          {error}
        </div>
      )}

      {/* Main content: inactive state OR master-detail split */}
      {!active && !loading ? (
        <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2.5 p-6 text-center">
          <div className="grid h-10 w-10 place-items-center rounded-xl border border-line bg-panel text-tx3">
            <Globe size={18} strokeWidth={1.6} />
          </div>
          <div className="max-w-[280px] space-y-1">
            <p className="text-[12px] font-medium text-tx">
              {bilingual("实时抓包待命中", "Live Network Capture Idle")}
            </p>
            <p className="text-[10.5px] leading-relaxed text-tx3">
              {inactiveMessage ||
                bilingual(
                  "当前会话尚未启动浏览器。打开实时浏览器或让 Agent 访问目标页面后，这里将自动捕获 API 请求。",
                  "No browser is active for this session yet. Start the live browser or let the Agent visit a page to capture API requests.",
                )}
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadList(false)}
            className="inline-flex h-7 items-center gap-1.5 rounded-md border border-line-strong bg-panel px-2.5 text-[11px] font-medium text-tx2 transition-colors hover:border-accent/45 hover:text-tx"
          >
            <RefreshCw size={11} />
            <span>{bilingual("重新检测", "Check Again")}</span>
          </button>
        </div>
      ) : (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {/* Request List (Master) */}
          <div
            className={cn(
              "min-h-0 overflow-auto overscroll-contain",
              selectedIndex !== null ? "basis-[46%] border-b border-line" : "flex-1",
            )}
          >
            {visibleEntries.length === 0 ? (
              <div className="flex h-full min-h-[140px] flex-col items-center justify-center gap-2 p-4 text-center text-[11px] text-tx3">
                <span>
                  {loading
                    ? bilingual("正在读取实时抓包…", "Loading live network capture…")
                    : bilingual("当前筛选条件下暂无匹配请求", "No requests match current filters")}
                </span>
                {!loading && (queryInput || methodFilter !== "ALL" || statusBucket !== "ALL" || skipStatic) && (
                  <button
                    type="button"
                    onClick={resetFilters}
                    className="rounded border border-line bg-panel px-2 py-1 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx"
                  >
                    {bilingual("重置筛选", "Reset filters")}
                  </button>
                )}
              </div>
            ) : (
              <ul role="list" className="divide-y divide-line/70">
                {visibleEntries.map((entry) => {
                  const selected = selectedIndex === entry.entry_index;
                  return (
                    <li key={`${entry.entry_index}:${entry.url}`}>
                      <button
                        type="button"
                        onClick={() => void loadDetail(entry.entry_index)}
                        aria-current={selected ? "true" : undefined}
                        className={cn(
                          "flex w-full items-center gap-1.5 px-2.5 py-1.5 text-left transition-colors",
                          selected
                            ? "bg-accent/12"
                            : "hover:bg-[var(--jh-hover)]",
                        )}
                      >
                        <span
                          className={cn(
                            "inline-flex w-[42px] shrink-0 items-center justify-center rounded border px-1 py-0.5 font-mono text-[9.5px] font-semibold leading-none",
                            methodBadgeClass(entry.method),
                          )}
                        >
                          {entry.method.slice(0, 6)}
                        </span>

                        <span
                          className={cn(
                            "inline-flex w-[32px] shrink-0 items-center justify-center rounded border px-1 py-0.5 font-mono text-[9.5px] font-semibold leading-none",
                            statusBadgeClass(entry.status),
                          )}
                        >
                          {entry.status || "—"}
                        </span>

                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1">
                            <span className="truncate font-mono text-[11px] font-medium text-tx">
                              {entry.path}
                            </span>
                            {entry.has_auth && (
                              <span
                                title={bilingual("包含鉴权 Header / Cookie（已脱敏）", "Contains redacted auth headers / cookies")}
                                className="shrink-0 text-amber"
                              >
                                <KeyRound size={10} />
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-1.5 font-mono text-[9.5px] text-tx3">
                            <span className="truncate">{entry.host || entry.url}</span>
                            <span className="shrink-0 opacity-60">#{entry.entry_index}</span>
                          </div>
                        </div>

                        <div className="flex shrink-0 flex-col items-end gap-0.5 font-mono text-[9.5px] text-tx3">
                          <span className="rounded bg-panel2 px-1 py-0.2 text-[9px] text-tx2">
                            {entry.resource_type}
                          </span>
                          <span>
                            {entry.size > 0 ? fmtBytes(entry.size) : "0 B"} · {formatDurationMs(entry.time_ms)}
                          </span>
                        </div>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          {/* Selected Request Detail Pane */}
          {selectedIndex !== null && (
            <section
              aria-label={bilingual("请求详情与逆向操作", "Request detail and reverse actions")}
              className="flex min-h-0 basis-[54%] flex-col bg-panel"
            >
              {/* Detail Header */}
              <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5">
                {detail && (
                  <>
                    <span
                      className={cn(
                        "rounded border px-1.5 py-0.5 font-mono text-[9.5px] font-semibold",
                        methodBadgeClass(detail.method),
                      )}
                    >
                      {detail.method}
                    </span>
                    <span
                      className={cn(
                        "rounded border px-1.5 py-0.5 font-mono text-[9.5px] font-semibold",
                        statusBadgeClass(detail.status),
                      )}
                    >
                      {detail.status || "—"}
                    </span>
                  </>
                )}
                <span
                  className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-tx"
                  title={detail?.url ?? `#${selectedIndex}`}
                >
                  {detail?.url ?? `#${selectedIndex}`}
                </span>
                {detail?.url && (
                  <button
                    type="button"
                    aria-label={bilingual("复制 URL", "Copy URL")}
                    title={bilingual("复制脱敏 URL", "Copy redacted URL")}
                    onClick={() => void handleCopyPlain("url", detail.url, " URL", "URL")}
                    className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-panel2 hover:text-tx"
                  >
                    {copiedKey === "url" ? <Check size={11} className="text-teal" /> : <Copy size={11} />}
                  </button>
                )}
                <button
                  type="button"
                  aria-label={bilingual("关闭详情", "Close detail")}
                  onClick={() => {
                    detailAbortRef.current?.abort();
                    setSelectedIndex(null);
                    setDetail(null);
                    setDetailError("");
                  }}
                  className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-panel2 hover:text-tx"
                >
                  <X size={12} />
                </button>
              </div>

              {/* Action Bar: Copy cURL / Copy httpx / Reverse with Agent */}
              <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-line bg-panel2/60 px-2.5 py-1.5">
                <button
                  type="button"
                  disabled={Boolean(actionBusy)}
                  onClick={() => void handleCopySnippet("curl")}
                  className="inline-flex h-6 items-center gap-1 rounded border border-line-strong bg-panel px-2 text-[10.5px] font-medium text-tx2 transition-colors hover:border-accent/45 hover:text-tx disabled:opacity-45"
                >
                  {actionBusy === "curl" ? (
                    <Loader2 size={11} className="animate-spin" />
                  ) : copiedKey === "curl" ? (
                    <Check size={11} className="text-teal" />
                  ) : (
                    <Terminal size={11} />
                  )}
                  <span>{bilingual("复制 cURL", "Copy cURL")}</span>
                </button>

                <button
                  type="button"
                  disabled={Boolean(actionBusy)}
                  onClick={() => void handleCopySnippet("httpx")}
                  className="inline-flex h-6 items-center gap-1 rounded border border-line-strong bg-panel px-2 text-[10.5px] font-medium text-tx2 transition-colors hover:border-accent/45 hover:text-tx disabled:opacity-45"
                >
                  {actionBusy === "httpx" ? (
                    <Loader2 size={11} className="animate-spin" />
                  ) : copiedKey === "httpx" ? (
                    <Check size={11} className="text-teal" />
                  ) : (
                    <Code2 size={11} />
                  )}
                  <span>{bilingual("复制 Python httpx", "Copy httpx")}</span>
                </button>

                <button
                  type="button"
                  disabled={Boolean(actionBusy)}
                  onClick={() => void handleReverseWithAgent()}
                  className="ml-auto inline-flex h-6 items-center gap-1 rounded border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] px-2.5 text-[10.5px] font-medium text-[var(--jh-brand)] transition-colors hover:border-[var(--jh-brand)] hover:bg-[var(--jh-brand-glow)] disabled:opacity-45"
                >
                  {actionBusy === "reverse" ? (
                    <Loader2 size={11} className="animate-spin" />
                  ) : (
                    <Sparkles size={11} />
                  )}
                  <span>{bilingual("发给 Agent 逆向", "Reverse with Agent")}</span>
                </button>
              </div>

              {/* Detail Tabs */}
              <div className="flex shrink-0 items-center gap-1 border-b border-line px-2.5 pt-1">
                {(
                  [
                    { id: "headers", zh: "请求头", en: "Headers" },
                    { id: "request", zh: "请求体", en: "Request Body" },
                    { id: "response", zh: "响应体", en: "Response Body" },
                  ] as const
                ).map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    aria-selected={detailTab === t.id}
                    onClick={() => setDetailTab(t.id)}
                    className={cn(
                      "border-b-2 px-2 py-1 text-[10.5px] font-medium transition-colors",
                      detailTab === t.id
                        ? "border-accent text-accent"
                        : "border-transparent text-tx3 hover:text-tx",
                    )}
                  >
                    {bilingual(t.zh, t.en)}
                  </button>
                ))}
              </div>

              {/* Detail Body */}
              <div className="min-h-0 flex-1 overflow-auto overscroll-contain p-2.5">
                {detailLoading ? (
                  <div className="flex items-center justify-center gap-1.5 py-6 text-[11px] text-tx3">
                    <Loader2 size={13} className="animate-spin" />
                    <span>{bilingual("正在读取脱敏详情…", "Loading redacted details…")}</span>
                  </div>
                ) : detailError ? (
                  <div className="rounded-md border border-danger/30 bg-danger/10 p-2.5 text-[10.5px] text-danger">
                    {detailError}
                  </div>
                ) : !detail ? null : detailTab === "headers" ? (
                  <div className="space-y-3 text-[10.5px]">
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-tx2">
                        {bilingual("请求头", "Request Headers")} ({Object.keys(detail.request_headers).length})
                      </span>
                      <button
                        type="button"
                        onClick={() =>
                          void handleCopyPlain("headers", formatHeadersForCopy(detail), "请求头", "headers")
                        }
                        className="inline-flex items-center gap-1 rounded border border-line bg-panel2 px-1.5 py-0.5 text-[10px] text-tx2 hover:text-tx"
                      >
                        {copiedKey === "headers" ? <Check size={10} className="text-teal" /> : <Copy size={10} />}
                        <span>{bilingual("复制", "Copy")}</span>
                      </button>
                    </div>

                    {Object.keys(detail.request_headers).length === 0 ? (
                      <p className="text-tx3">{bilingual("暂无捕获到的请求头", "No request headers captured")}</p>
                    ) : (
                      <div className="divide-y divide-line/60 rounded-md border border-line bg-bg/70 font-mono text-[10px]">
                        {Object.entries(detail.request_headers).map(([k, v]) => (
                          <div key={k} className="flex gap-2 px-2 py-1">
                            <span className="w-[38%] shrink-0 break-all font-medium text-tx2">{k}</span>
                            <span
                              className={cn(
                                "min-w-0 flex-1 break-all",
                                isRedactedValue(v) ? "text-amber" : "text-tx",
                              )}
                            >
                              {v || "—"}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}

                    {Object.keys(detail.response_headers).length > 0 && (
                      <div className="space-y-1.5">
                        <div className="font-medium text-tx2">
                          {bilingual("响应头", "Response Headers")} ({Object.keys(detail.response_headers).length})
                        </div>
                        <div className="divide-y divide-line/60 rounded-md border border-line bg-bg/70 font-mono text-[10px]">
                          {Object.entries(detail.response_headers).map(([k, v]) => (
                            <div key={k} className="flex gap-2 px-2 py-1">
                              <span className="w-[38%] shrink-0 break-all font-medium text-tx2">{k}</span>
                              <span
                                className={cn(
                                  "min-w-0 flex-1 break-all",
                                  isRedactedValue(v) ? "text-amber" : "text-tx",
                                )}
                              >
                                {v || "—"}
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {detail.token_origins.length > 0 && (
                      <div className="space-y-1.5">
                        <div className="font-medium text-tx2">
                          {bilingual("上游凭据来源追踪", "Upstream Token Origins")}
                        </div>
                        <div className="space-y-1">
                          {detail.token_origins.map((origin, idx) => (
                            <div
                              key={`${origin.target}-${idx}`}
                              className="rounded-md border border-amber/30 bg-amber/8 px-2 py-1.5 font-mono text-[10px]"
                            >
                              <div className="flex items-center justify-between gap-2 text-amber">
                                <span className="font-semibold">{origin.target}</span>
                                <span>#{origin.origin_entry_index} · {origin.found_in}</span>
                              </div>
                              <div className="mt-0.5 truncate text-tx2">
                                {origin.origin_method} {origin.origin_url}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                ) : detailTab === "request" ? (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between text-[10.5px]">
                      <span className="font-medium text-tx2">
                        {bilingual("请求体（已脱敏）", "Request Body (Redacted)")}
                      </span>
                      {reqBodyFormatted && (
                        <button
                          type="button"
                          onClick={() =>
                            void handleCopyPlain("req_body", reqBodyFormatted, "请求体", "request body")
                          }
                          className="inline-flex items-center gap-1 rounded border border-line bg-panel2 px-1.5 py-0.5 text-[10px] text-tx2 hover:text-tx"
                        >
                          {copiedKey === "req_body" ? <Check size={10} className="text-teal" /> : <Copy size={10} />}
                          <span>{bilingual("复制", "Copy")}</span>
                        </button>
                      )}
                    </div>
                    {reqBodyFormatted ? (
                      <pre className="overflow-auto whitespace-pre-wrap break-all rounded-md border border-line bg-bg/80 p-2 font-mono text-[10.5px] leading-relaxed text-tx">
                        {reqBodyFormatted}
                      </pre>
                    ) : (
                      <div className="py-6 text-center text-[11px] text-tx3">
                        {bilingual("该请求无请求体", "This request has no body")}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between text-[10.5px]">
                      <span className="font-medium text-tx2">
                        {bilingual("响应体预览（已脱敏）", "Response Body Preview (Redacted)")}
                      </span>
                      {respBodyFormatted && (
                        <button
                          type="button"
                          onClick={() =>
                            void handleCopyPlain("resp_body", respBodyFormatted, "响应体", "response body")
                          }
                          className="inline-flex items-center gap-1 rounded border border-line bg-panel2 px-1.5 py-0.5 text-[10px] text-tx2 hover:text-tx"
                        >
                          {copiedKey === "resp_body" ? <Check size={10} className="text-teal" /> : <Copy size={10} />}
                          <span>{bilingual("复制", "Copy")}</span>
                        </button>
                      )}
                    </div>
                    {respBodyFormatted ? (
                      <pre className="overflow-auto whitespace-pre-wrap break-all rounded-md border border-line bg-bg/80 p-2 font-mono text-[10.5px] leading-relaxed text-tx">
                        {respBodyFormatted}
                      </pre>
                    ) : (
                      <div className="py-6 text-center text-[11px] text-tx3">
                        {bilingual("暂无可展示的响应体内容", "No response body captured")}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </section>
          )}
        </div>
      )}
    </div>
  );
}

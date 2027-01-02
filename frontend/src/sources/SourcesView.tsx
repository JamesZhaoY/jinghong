import { tr } from "@/i18n";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  AlertTriangle,
  ArrowDown,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Copy,
  Download,
  Eye,
  EyeOff,
  FilePlus2,
  FileText,
  Globe,
  History,
  KeyRound,
  Layers,
  Loader2,
  Mail,
  Pencil,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
  Square,
  Terminal,
  Trash2,
  Upload,
} from "lucide-react";
import { ApiError, del, get, listOf, patch, post } from "@/lib/api";
import { lazyRetry } from "@/lib/lazyRetry";

const SourceBatchPanel = lazyRetry(() => import("./SourceBatchPanel").then((m) => ({ default: m.SourceBatchPanel })));
const SourceCronEditor = lazyRetry(() => import("./SourceCronEditor").then((m) => ({ default: m.SourceCronEditor })));
import { events } from "@/lib/ws";
import { copyText, fmtDay, fmtDuration, fmtRelative } from "@/lib/format";
import type {
  SourceExecution,
  SourceParamSpec,
  SourceParamsSchema,
  SourceRevision,
  SourceScript,
  VaultEntry,
} from "@/lib/types";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { TextDiffView } from "@/components/TextDiffView";
import { Button, EmptyState, IconButton, Input, Pill, Select, Switch, Textarea } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { cn } from "@/components/ui/cn";
import { useTopbarSlot } from "@/shell/topbarSlot";
import { SourceImportDialog } from "./SourceImportDialog";

const CodeBlock = lazy(() => import("@/chat/CodeBlock"));

function SourceElapsedBadge({ status, startedAt, exitCode }: { status: string; startedAt?: number; exitCode?: number | null }) {
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    if (status !== "running" || !startedAt) {
      setElapsed(0);
      return;
    }
    const tick = () => {
      if (!document.hidden) setElapsed(Math.max(0, Date.now() / 1000 - startedAt));
    };
    setElapsed(Math.max(0, Date.now() / 1000 - startedAt));
    const id = window.setInterval(tick, 250);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [status, startedAt]);
  if (status === "running") return <> · {elapsed.toFixed(1)}s</>;
  if (exitCode !== null && exitCode !== undefined) return <> ({exitCode})</>;
  return null;
}

type LogicalLogLine = { id: number; stream: LogChunk["stream"]; text: string };

function appendChunksToLines(out: LogicalLogLine[], chunks: LogChunk[], startIdx: number): void {
  for (let c = startIdx; c < chunks.length; c += 1) {
    const chunk = chunks[c];
    const parts = chunk.text.split("\n");
    for (let i = 0; i < parts.length; i += 1) {
      const seg = parts[i];
      if (
        i === 0 &&
        out.length > 0 &&
        !out[out.length - 1].text.endsWith("\n") &&
        out[out.length - 1].stream === chunk.stream
      ) {
        out[out.length - 1] = {
          ...out[out.length - 1],
          text: out[out.length - 1].text + seg + (i < parts.length - 1 ? "\n" : ""),
        };
      } else if (seg !== "" || i < parts.length - 1) {
        out.push({
          id: chunk.id * 1000 + i,
          stream: chunk.stream,
          text: seg + (i < parts.length - 1 ? "\n" : ""),
        });
      }
    }
  }
}

function SourceLogTerminal({
  chunks,
  hasTotalLogs,
  isRunning,
  pinnedBottom,
  terminalRef,
  onScroll,
}: {
  chunks: LogChunk[];
  hasTotalLogs: boolean;
  isRunning: boolean;
  pinnedBottom: boolean;
  terminalRef: React.RefObject<HTMLDivElement | null>;
  onScroll: () => void;
}) {
  // Incrementally append new chunks into logical lines so streaming logs stay O(delta) instead of
  // re-splitting thousands of chunks on every frame.
  const lineCacheRef = useRef<{ firstId: number; lastId: number; count: number; lines: LogicalLogLine[] }>({
    firstId: -1,
    lastId: -1,
    count: 0,
    lines: [],
  });
  const lines = useMemo(() => {
    const cache = lineCacheRef.current;
    if (chunks.length === 0) {
      cache.firstId = -1;
      cache.lastId = -1;
      cache.count = 0;
      cache.lines = [];
      return cache.lines;
    }
    const isPureAppend =
      cache.count > 0 &&
      chunks.length >= cache.count &&
      chunks[0].id === cache.firstId &&
      chunks[cache.count - 1].id === cache.lastId;
    if (isPureAppend) {
      if (chunks.length === cache.count) return cache.lines;
      const next = cache.lines.slice();
      appendChunksToLines(next, chunks, cache.count);
      cache.lastId = chunks[chunks.length - 1].id;
      cache.count = chunks.length;
      cache.lines = next;
      return next;
    }
    const rebuilt: LogicalLogLine[] = [];
    appendChunksToLines(rebuilt, chunks, 0);
    cache.firstId = chunks[0].id;
    cache.lastId = chunks[chunks.length - 1].id;
    cache.count = chunks.length;
    cache.lines = rebuilt;
    return rebuilt;
  }, [chunks]);

  const useVirt = lines.length > 160;
  const virtualizer = useVirtualizer({
    count: useVirt ? lines.length : 0,
    getScrollElement: () => terminalRef.current,
    estimateSize: () => 20,
    overscan: 20,
  });

  useEffect(() => {
    if (!pinnedBottom || lines.length === 0) return;
    if (useVirt) {
      virtualizer.scrollToIndex(lines.length - 1, { align: "end" });
      return;
    }
    const el = terminalRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines.length, pinnedBottom, useVirt, virtualizer, terminalRef]);

  return (
    <div
      ref={terminalRef}
      onScroll={onScroll}
      data-testid="source-live-terminal"
      className="min-h-0 flex-1 overflow-auto p-3 font-mono text-[11.5px] leading-[1.6] whitespace-pre-wrap break-words"
    >
      {lines.length === 0 ? (
        <span className="text-[color:var(--jh-terminal-fg)]/45">
          {hasTotalLogs
            ? tr("没有匹配的日志输出")
            : isRunning
              ? tr("进程已启动，正在等待实时日志输出…")
              : tr("点击上方「一键执行」在隔离沙盒中运行脚本，日志将在此实时流式输出。")}
        </span>
      ) : useVirt ? (
        <div style={{ height: virtualizer.getTotalSize(), position: "relative", width: "100%" }}>
          {virtualizer.getVirtualItems().map((vRow) => {
            const line = lines[vRow.index];
            return (
              <div
                key={line.id}
                data-index={vRow.index}
                ref={virtualizer.measureElement}
                style={{
                  position: "absolute",
                  top: 0,
                  left: 0,
                  width: "100%",
                  transform: `translateY(${vRow.start}px)`,
                }}
                className={
                  line.stream === "stderr"
                    ? "text-[color:var(--jh-terminal-err)]"
                    : line.stream === "system"
                    ? "text-[color:var(--jh-terminal-sys)]"
                    : "text-[color:var(--jh-terminal-fg)]"
                }
              >
                {line.text.endsWith("\n") ? line.text.slice(0, -1) || "\u00a0" : line.text}
              </div>
            );
          })}
        </div>
      ) : (
        lines.map((line) => (
          <div
            key={line.id}
            className={
              line.stream === "stderr"
                ? "text-[color:var(--jh-terminal-err)]"
                : line.stream === "system"
                ? "text-[color:var(--jh-terminal-sys)]"
                : "text-[color:var(--jh-terminal-fg)]"
            }
          >
            {line.text.endsWith("\n") ? line.text.slice(0, -1) || "\u00a0" : line.text}
          </div>
        ))
      )}
    </div>
  );
}

interface SourceSite {
  site: string;
  count: number;
}

interface LogChunk {
  id: number;
  stream: "stdout" | "stderr" | "system";
  text: string;
  ts: number;
}

interface BufferedWsExec {
  logs: Array<{ seq: number; stream: LogChunk["stream"]; text: string; ts: number }>;
  status?: Partial<SourceExecution>;
  updatedAt: number;
}

interface EditorState {
  id: string;
  site: string;
  title: string;
  filename: string;
  language: string;
  description: string;
  code: string;
  tags: string;
  default_use_proxy: boolean;
  default_proxy_region: string;
  default_use_mail: boolean;
  default_mail_provider: string;
  default_mail_domain: string;
}

const LANG_LABELS: Record<string, string> = {
  python: "Python",
  bash: "Bash",
  javascript: "JavaScript",
  typescript: "TypeScript",
  other: "Other",
};

const PROXY_REGIONS = [
  { value: "any", label: () => tr("自动（any）") },
  { value: "us", label: () => "US" },
  { value: "uk", label: () => "UK" },
  { value: "jp", label: () => "JP" },
  { value: "de", label: () => "DE" },
  { value: "sg", label: () => "SG" },
  { value: "hk", label: () => "HK" },
  { value: "ca", label: () => "CA" },
];

const MAIL_PROVIDERS = [
  { value: "any", label: () => tr("自动（优先可用池）") },
  { value: "domain", label: () => tr("域名邮箱") },
  { value: "icloud", label: () => tr("iCloud 隐私邮箱") },
  { value: "microsoft", label: () => "Microsoft" },
];

const TIMEOUT_OPTIONS = [60, 180, 300, 600];

const SCHEDULE_INTERVAL_OPTIONS = [
  { value: "15", label: () => tr("每 15 分钟") },
  { value: "30", label: () => tr("每 30 分钟") },
  { value: "60", label: () => tr("每 1 小时") },
  { value: "180", label: () => tr("每 3 小时") },
  { value: "360", label: () => tr("每 6 小时") },
  { value: "720", label: () => tr("每 12 小时") },
  { value: "1440", label: () => tr("每 24 小时") },
];

function serializeOutputsCsv(rows: Record<string, unknown>[]): string {
  const keys: string[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    for (const k of Object.keys(row)) {
      if (!seen.has(k)) {
        seen.add(k);
        keys.push(k);
      }
    }
  }
  const esc = (val: unknown): string => {
    if (val === null || val === undefined) return "";
    const raw = typeof val === "object" ? JSON.stringify(val) : String(val);
    if (/[",\r\n]/.test(raw)) return `"${raw.replace(/"/g, '""')}"`;
    return raw;
  };
  const lines = [keys.map(esc).join(",")];
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    lines.push(keys.map((k) => esc((row as Record<string, unknown>)[k])).join(","));
  }
  return `\uFEFF${lines.join("\r\n")}`;
}

const PYTHON_STARTER_TEMPLATE = `#!/usr/bin/env python3
"""示例脚本：自动识别参数，默认使用系统代理池与系统邮箱池。"""

import argparse
import jinghong_runtime as jh


def main() -> None:
    parser = argparse.ArgumentParser(description="示例批量任务脚本")
    parser.add_argument("--count", type=int, default=1, help="执行轮次")
    parser.add_argument("--target", type=str, default="https://example.com", help="目标站点地址")
    parser.add_argument("--verbose", action="store_true", help="输出详细调试日志")
    args = parser.parse_args()

    print(f"目标站点: {args.target}, 轮次: {args.count}")
    proxy_url = jh.get_proxy()
    geo = jh.get_proxy_geo()
    print(f"当前系统代理: {proxy_url or '未启用'} | 出口: {geo.get('country_code', '-')} {geo.get('ip', '-')}")

    for idx in range(1, args.count + 1):
        ident = jh.generate_identity()
        profile = (ident.get("identities") or [ident])[0]
        print(f"[{idx}/{args.count}] 生成身份: {profile.get('username')} / {profile.get('full_name')}")
        if jh.get_mail_config().get("enabled"):
            mail = jh.lease_email(target_scope=args.target)
            print(f"[{idx}/{args.count}] 分配系统邮箱: {mail.get('email')}")


if __name__ == "__main__":
    main()
`;

const emptyEditor = (defaultSite = ""): EditorState => ({
  id: "",
  site: defaultSite,
  title: "",
  filename: "script.py",
  language: "python",
  description: "",
  code: "",
  tags: "",
  default_use_proxy: true,
  default_proxy_region: "any",
  default_use_mail: true,
  default_mail_provider: "any",
  default_mail_domain: "",
});

function statusTone(status?: string): "ok" | "err" | "warn" | "accent" | "idle" {
  switch (status) {
    case "succeeded":
      return "ok";
    case "failed":
      return "err";
    case "running":
      return "accent";
    case "stopped":
    case "timeout":
      return "warn";
    default:
      return "idle";
  }
}

function statusLabel(status?: string): string {
  switch (status) {
    case "running":
      return tr("运行中");
    case "succeeded":
      return tr("执行成功");
    case "failed":
      return tr("执行失败");
    case "stopped":
      return tr("已停止");
    case "timeout":
      return tr("已超时");
    default:
      return tr("未运行");
  }
}

function initParamValues(params: SourceParamSpec[]): Record<string, string | boolean> {
  const out: Record<string, string | boolean> = {};
  for (const p of params) {
    if (p.type === "bool") {
      out[p.name] = Boolean(p.default);
    } else if (Array.isArray(p.default)) {
      out[p.name] = p.default.map((item) => String(item)).join(", ");
    } else if (p.default !== null && p.default !== undefined) {
      out[p.name] = String(p.default);
    } else if (p.type === "choice" && p.choices.length > 0 && p.required) {
      out[p.name] = p.choices[0];
    } else {
      out[p.name] = "";
    }
  }
  return out;
}

function parseExtraEnvText(raw: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    const val = trimmed.slice(eq + 1).trim();
    if (key) out[key] = val;
  }
  return out;
}

let nextChunkId = 1;

function textToLogChunks(logText: string): LogChunk[] {
  if (!logText) return [];
  const lines = logText.split(/(?<=\n)/);
  return lines.map((line) => ({
    id: nextChunkId++,
    stream: line.startsWith("[jinghong]") ? "system" : "stdout",
    text: line,
    ts: 0,
  }));
}

function formatSiteLabel(site: string): string {
  return !site || site === "通用" ? tr("通用") : site;
}

function fmtExecDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return fmtDuration(ms / 1000);
}

export function SourcesView() {
  const [sources, setSources] = useState<SourceScript[]>([]);
  const [sites, setSites] = useState<SourceSite[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [detail, setDetail] = useState<SourceScript | null>(null);
  const [executions, setExecutions] = useState<SourceExecution[]>([]);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [siteFilter, setSiteFilter] = useState("");
  const [scheduledOnly, setScheduledOnly] = useState(false);
  const [activeTab, setActiveTab] = useState<"runner" | "batch" | "cron" | "code">("runner");

  // Dynamic parameter & runtime controls
  const [paramValues, setParamValues] = useState<Record<string, string | boolean>>({});
  const [revealedSecrets, setRevealedSecrets] = useState<Record<string, boolean>>({});
  const [useProxy, setUseProxy] = useState(true);
  const [proxyRegion, setProxyRegion] = useState("any");
  const [useMail, setUseMail] = useState(true);
  const [mailProvider, setMailProvider] = useState("any");
  const [mailDomain, setMailDomain] = useState("");
  const [timeoutSec, setTimeoutSec] = useState(300);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [extraArgs, setExtraArgs] = useState("");
  const [extraEnvText, setExtraEnvText] = useState("");
  const [vaultEntries, setVaultEntries] = useState<VaultEntry[]>([]);
  const [vaultQuery, setVaultQuery] = useState("");
  const [selectedVaultIds, setSelectedVaultIds] = useState<string[]>([]);
  const [showVaultPicker, setShowVaultPicker] = useState(false);
  const [autoSaveVault, setAutoSaveVault] = useState(false);
  const [exportingOutputs, setExportingOutputs] = useState(false);
  const [logStreamFilter, setLogStreamFilter] = useState<"all" | "stdout" | "stderr" | "system">("all");
  const [logKeyword, setLogKeyword] = useState("");
  const [showAllExecs, setShowAllExecs] = useState(false);

  // Schedule & Revision History modals
  const [scheduleModalOpen, setScheduleModalOpen] = useState(false);
  const [scheduleEnabled, setScheduleEnabled] = useState(false);
  const [scheduleIntervalMin, setScheduleIntervalMin] = useState(60);
  const [savingSchedule, setSavingSchedule] = useState(false);

  const [revisionsOpen, setRevisionsOpen] = useState(false);
  const [revisions, setRevisions] = useState<SourceRevision[]>([]);
  const [revisionsLoading, setRevisionsLoading] = useState(false);
  const [activeRevision, setActiveRevision] = useState<SourceRevision | null>(null);
  const [revisionDetailLoading, setRevisionDetailLoading] = useState(false);
  const [restoringRevId, setRestoringRevId] = useState("");

  // Live execution & streaming terminal logs
  const [currentExec, setCurrentExec] = useState<SourceExecution | null>(null);
  const [logChunks, setLogChunks] = useState<LogChunk[]>([]);
  const [startingSourceId, setStartingSourceId] = useState("");
  const [stoppingExecId, setStoppingExecId] = useState("");
  const [deletingSourceId, setDeletingSourceId] = useState("");
  const [pinnedBottom, setPinnedBottom] = useState(true);
  const [copiedCode, setCopiedCode] = useState(false);

  // Create / Edit / Import modal state
  const [editor, setEditor] = useState<EditorState | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editorSchema, setEditorSchema] = useState<SourceParamsSchema | null>(null);

  const terminalRef = useRef<HTMLDivElement | null>(null);
  const currentExecIdRef = useRef("");
  const lastLogSeqRef = useRef(0);
  const pendingLogChunksRef = useRef<LogChunk[]>([]);
  const logFlushRafRef = useRef<number | null>(null);
  const logFlushTimerRef = useRef<number | null>(null);
  const vaultEntriesLoadedRef = useRef(false);
  const wsBufferRef = useRef<Map<string, BufferedWsExec>>(new Map());
  const selectedIdRef = useRef("");
  const siteFilterRef = useRef("");
  const queryRef = useRef("");
  const pendingSelectRef = useRef("");
  const listReqSeq = useRef(0);
  const detailReqSeq = useRef(0);
  const execReqSeq = useRef(0);
  const execListSeqRef = useRef(0);
  const revListSeqRef = useRef(0);
  const revReqSeqRef = useRef(0);
  const focusSeqRef = useRef(0);
  const skipDetailLoadIdRef = useRef("");
  const { confirm, confirmNode } = useConfirm();
  const focusedSourceId = useUi((s) => s.focusedSourceId);
  const focusedSiteFilter = useUi((s) => s.focusedSiteFilter);

  useEffect(() => {
    if (!focusedSiteFilter || focusedSiteFilter.view !== "sources") return;
    const targetSite = focusedSiteFilter.site;
    useUi.getState().clearFocusedSiteFilter();
    setScheduledOnly(false);
    setQuery("");
    setSiteFilter(targetSite);
  }, [focusedSiteFilter]);

  useEffect(() => {
    currentExecIdRef.current = currentExec?.id ?? "";
  }, [currentExec?.id]);

  useEffect(() => {
    selectedIdRef.current = selectedId;
  }, [selectedId]);

  useEffect(() => {
    siteFilterRef.current = siteFilter;
    queryRef.current = query;
  }, [siteFilter, query]);

  const attachExecutionSnapshot = useCallback((exec: SourceExecution): SourceExecution => {
    currentExecIdRef.current = exec.id;
    const baseSeq = Number(exec.log_seq ?? 0);
    lastLogSeqRef.current = baseSeq;
    pendingLogChunksRef.current = [];
    if (logFlushTimerRef.current !== null) {
      window.clearTimeout(logFlushTimerRef.current);
      logFlushTimerRef.current = null;
    }
    if (logFlushRafRef.current !== null) {
      window.cancelAnimationFrame(logFlushRafRef.current);
      logFlushRafRef.current = null;
    }
    const baseChunks = textToLogChunks(exec.log_text || "");
    let mergedExec: SourceExecution = exec;
    let nextChunks = baseChunks;
    if (exec.status !== "running") {
      // Finished SQLite records already contain the complete scrubbed log & terminal state;
      // drop any residual WS buffer to avoid duplicating logs or regressing status.
      wsBufferRef.current.delete(exec.id);
    } else {
      const buffered = wsBufferRef.current.get(exec.id);
      if (buffered) {
        if (buffered.logs.length > 0) {
          const extra: LogChunk[] = [];
          for (const item of buffered.logs) {
            if (item.seq > 0) {
              if (item.seq <= lastLogSeqRef.current) continue;
              lastLogSeqRef.current = item.seq;
            } else if (baseChunks.length > 0) {
              continue;
            }
            extra.push({ id: nextChunkId++, stream: item.stream, text: item.text, ts: item.ts });
          }
          if (extra.length > 0) nextChunks = [...baseChunks, ...extra];
        }
        if (buffered.status) {
          mergedExec = { ...mergedExec, ...buffered.status };
        }
        wsBufferRef.current.delete(exec.id);
      }
    }
    setCurrentExec(mergedExec);
    setLogChunks(nextChunks);
    setPinnedBottom(true);
    return mergedExec;
  }, []);

  const syncRuntimeFromSource = useCallback((src: SourceScript) => {
    const schemaParams = src.params_schema?.params ?? [];
    const baseValues = initParamValues(schemaParams);
    if (src.schedule_params && typeof src.schedule_params === "object") {
      for (const spec of schemaParams) {
        if (!(spec.name in src.schedule_params)) continue;
        const savedVal = src.schedule_params[spec.name];
        if (spec.type === "bool") {
          baseValues[spec.name] = Boolean(savedVal);
        } else if (Array.isArray(savedVal)) {
          baseValues[spec.name] = savedVal.map((item) => String(item)).join(", ");
        } else if (savedVal !== null && savedVal !== undefined) {
          baseValues[spec.name] = String(savedVal);
        }
      }
    }
    setParamValues(baseValues);
    setRevealedSecrets({});
    setUseProxy(src.default_use_proxy !== false);
    setProxyRegion((src.default_proxy_region || "any").trim().toLowerCase() || "any");
    setUseMail(src.default_use_mail !== false);
    const nextProvider = (src.default_mail_provider || "any").trim().toLowerCase() || "any";
    setMailProvider(nextProvider);
    setMailDomain(nextProvider === "domain" || nextProvider === "any" ? src.default_mail_domain || "" : "");
    setSelectedVaultIds([]);
    setAutoSaveVault(false);
    setShowVaultPicker(Boolean(src.runtime_hints?.uses_vault_read));
    setActiveTab(src.executable === false ? "code" : "runner");
  }, []);

  useEffect(() => {
    if (!showVaultPicker || vaultEntriesLoadedRef.current) return;
    vaultEntriesLoadedRef.current = true;
    get<{ entries?: VaultEntry[] }>("/api/vault/entries")
      .then((d) => setVaultEntries(listOf<VaultEntry>(d, ["entries"])))
      .catch(() => {
        vaultEntriesLoadedRef.current = false;
      });
  }, [showVaultPicker]);

  const loadExecutionDetail = useCallback(
    async (execId: string, expectedSourceId?: string) => {
      const seq = ++execReqSeq.current;
      const wantedSource = expectedSourceId ?? selectedIdRef.current;
      try {
        const data = await get<{ execution?: SourceExecution }>(`/api/sources/executions/${encodeURIComponent(execId)}`);
        if (seq !== execReqSeq.current) return;
        const exec = data?.execution;
        if (!exec) return;
        if (wantedSource && exec.source_id && exec.source_id !== selectedIdRef.current) return;
        attachExecutionSnapshot(exec);
      } catch (err) {
        if (seq !== execReqSeq.current) return;
        toast(err instanceof ApiError ? err.detail : tr("执行记录读取失败"), true);
      }
    },
    [attachExecutionSnapshot]
  );

  useEffect(() => {
    if (!focusedSourceId) return;
    const targetId = focusedSourceId;
    useUi.getState().clearFocusedSource();
    const seq = ++focusSeqRef.current;
    pendingSelectRef.current = targetId;
    setScheduledOnly(false);
    if (siteFilterRef.current || queryRef.current) {
      listReqSeq.current += 1;
      setSiteFilter("");
      setQuery("");
    }
    get<{
      source?: SourceScript;
      executions?: SourceExecution[];
      active_executions?: Array<{ id: string }>;
    }>(`/api/sources/${encodeURIComponent(targetId)}`)
      .then((data) => {
        if (seq !== focusSeqRef.current) return;
        const src = data?.source;
        if (!src) {
          pendingSelectRef.current = "";
          toast(tr("该源码不存在或已被删除"), true);
          return;
        }
        detailReqSeq.current += 1;
        execReqSeq.current += 1;
        execListSeqRef.current += 1;
        revListSeqRef.current += 1;
        revReqSeqRef.current += 1;
        setScheduleModalOpen(false);
        setRevisionsOpen(false);
        setDetailLoading(false);
        const prevSelectedId = selectedIdRef.current;
        if (prevSelectedId !== src.id) {
          skipDetailLoadIdRef.current = src.id;
        }
        selectedIdRef.current = src.id;
        setSelectedId(src.id);
        setDetail(src);
        const execList = data?.executions ?? [];
        setExecutions(execList);
        syncRuntimeFromSource(src);
        setExtraArgs("");
        setExtraEnvText("");
        const runningId = data?.active_executions?.[0]?.id || execList.find((e) => e.status === "running")?.id;
        if (runningId) {
          void loadExecutionDetail(runningId, src.id);
        } else {
          currentExecIdRef.current = "";
          lastLogSeqRef.current = 0;
          setCurrentExec(null);
          setLogChunks([]);
        }
      })
      .catch((err) => {
        if (seq !== focusSeqRef.current) return;
        pendingSelectRef.current = "";
        toast(err instanceof ApiError ? err.detail : tr("源码读取失败"), true);
      });
  }, [focusedSourceId, loadExecutionDetail, syncRuntimeFromSource]);

  const loadList = useCallback(async (): Promise<string> => {
    const seq = ++listReqSeq.current;
    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (siteFilter) params.set("site", siteFilter);
      if (query.trim()) params.set("q", query.trim());
      const qs = params.toString();
      const data = await get<{ sources?: SourceScript[]; sites?: SourceSite[] }>(
        `/api/sources${qs ? `?${qs}` : ""}`
      );
      if (seq !== listReqSeq.current) return selectedIdRef.current;
      const list = listOf<SourceScript>(data, ["sources", "items"]);
      setSources(list);
      setSites(listOf<SourceSite>(data, ["sites"]) || []);
      const wanted = pendingSelectRef.current;
      pendingSelectRef.current = "";
      let nextSelectedId = "";
      if (wanted && list.some((s) => s.id === wanted)) {
        nextSelectedId = wanted;
      } else {
        const cur = selectedIdRef.current;
        nextSelectedId = cur && list.some((s) => s.id === cur) ? cur : list[0]?.id ?? "";
      }
      setSelectedId(nextSelectedId);
      return nextSelectedId;
    } catch (err) {
      if (seq !== listReqSeq.current) return selectedIdRef.current;
      setError(err instanceof ApiError ? err.detail : tr("源码列表读取失败"));
      return selectedIdRef.current;
    } finally {
      if (seq === listReqSeq.current) setLoading(false);
    }
  }, [query, siteFilter]);

  useEffect(() => {
    const t = window.setTimeout(loadList, query ? 220 : 0);
    return () => {
      window.clearTimeout(t);
      listReqSeq.current += 1;
    };
  }, [loadList, query]);

  const loadDetail = useCallback(
    async (id: string) => {
      const seq = ++detailReqSeq.current;
      execReqSeq.current += 1;
      execListSeqRef.current += 1;
      revListSeqRef.current += 1;
      revReqSeqRef.current += 1;
      // Always clear previous script's detail/execution state immediately on switch or empty selection
      // so stale Run/Edit/Delete controls or WS streams can never act on a different script.
      currentExecIdRef.current = "";
      lastLogSeqRef.current = 0;
      setDetail(null);
      setExecutions([]);
      setCurrentExec(null);
      setLogChunks([]);
      pendingLogChunksRef.current = [];
      if (logFlushTimerRef.current !== null) {
        window.clearTimeout(logFlushTimerRef.current);
        logFlushTimerRef.current = null;
      }
      if (logFlushRafRef.current !== null) {
        window.cancelAnimationFrame(logFlushRafRef.current);
        logFlushRafRef.current = null;
      }
      setParamValues({});
      setRevealedSecrets({});
      setSelectedVaultIds([]);
      setAutoSaveVault(false);
      setShowVaultPicker(false);
      setScheduleModalOpen(false);
      setRevisionsOpen(false);
      setExtraArgs("");
      setExtraEnvText("");
      if (!id) {
        setDetailLoading(false);
        return;
      }
      setDetailLoading(true);
      try {
        const data = await get<{
          source?: SourceScript;
          executions?: SourceExecution[];
          active_executions?: Array<{ id: string }>;
        }>(`/api/sources/${encodeURIComponent(id)}`);
        if (seq !== detailReqSeq.current || id !== selectedIdRef.current) return;
        const src = data?.source ?? null;
        setDetail(src);
        const execList = data?.executions ?? [];
        setExecutions(execList);
        if (src) {
          syncRuntimeFromSource(src);
          setExtraArgs("");
          setExtraEnvText("");

          const runningId = data?.active_executions?.[0]?.id || execList.find((e) => e.status === "running")?.id;
          if (runningId) {
            void loadExecutionDetail(runningId, src.id);
          } else {
            currentExecIdRef.current = "";
            lastLogSeqRef.current = 0;
            setCurrentExec(null);
            setLogChunks([]);
          }
        }
      } catch (err) {
        if (seq !== detailReqSeq.current) return;
        toast(err instanceof ApiError ? err.detail : tr("源码读取失败"), true);
      } finally {
        if (seq === detailReqSeq.current) setDetailLoading(false);
      }
    },
    [loadExecutionDetail, syncRuntimeFromSource]
  );

  useEffect(() => {
    if (selectedId && skipDetailLoadIdRef.current === selectedId) {
      skipDetailLoadIdRef.current = "";
      return;
    }
    skipDetailLoadIdRef.current = "";
    void loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  // Real-time WebSocket subscription with per-exec_id pre-response buffering & monotonic seq deduplication
  useEffect(() => {
    const pruneBuffer = () => {
      const now = Date.now();
      for (const [k, entry] of wsBufferRef.current.entries()) {
        if (now - entry.updatedAt > 15_000) wsBufferRef.current.delete(k);
      }
    };
    return events.subscribe((msg) => {
      if (msg.event === "source_exec_log" && msg.data) {
        const eid = String(msg.data.exec_id || "");
        const text = String(msg.data.text || "");
        if (!eid || !text) return;
        const streamRaw = String(msg.data.stream || "stdout");
        const stream: LogChunk["stream"] =
          streamRaw === "stderr" ? "stderr" : streamRaw === "system" ? "system" : "stdout";
        const seqNum = Number(msg.data.seq ?? 0);
        const ts = Number(msg.data.ts || 0);

        if (eid !== currentExecIdRef.current) {
          pruneBuffer();
          const cur = wsBufferRef.current.get(eid) ?? { logs: [], updatedAt: Date.now() };
          cur.logs.push({ seq: seqNum, stream, text, ts });
          if (cur.logs.length > 500) cur.logs = cur.logs.slice(-400);
          cur.updatedAt = Date.now();
          wsBufferRef.current.set(eid, cur);
          return;
        }
        if (seqNum > 0) {
          if (seqNum <= lastLogSeqRef.current) return;
          lastLogSeqRef.current = seqNum;
        }
        pendingLogChunksRef.current.push({ id: nextChunkId++, stream, text, ts });
        if (pendingLogChunksRef.current.length > 4000) {
          pendingLogChunksRef.current = pendingLogChunksRef.current.slice(-3000);
        }
        if (logFlushTimerRef.current === null && logFlushRafRef.current === null) {
          logFlushTimerRef.current = window.setTimeout(() => {
            logFlushTimerRef.current = null;
            logFlushRafRef.current = window.requestAnimationFrame(() => {
              logFlushRafRef.current = null;
              const batch = pendingLogChunksRef.current;
              if (!batch.length) return;
              pendingLogChunksRef.current = [];
              setLogChunks((prev) => {
                const next = [...prev, ...batch];
                return next.length > 4000 ? next.slice(next.length - 3000) : next;
              });
            });
          }, 50);
        }
      } else if (msg.event === "source_exec_status" && msg.data) {
        const eid = String(msg.data.exec_id || "");
        const sid = String(msg.data.source_id || "");
        const st = String(msg.data.status || "");
        const patchStatus: Partial<SourceExecution> = {
          ...(st ? { status: st } : {}),
          ...(msg.data.exit_code !== undefined ? { exit_code: msg.data.exit_code } : {}),
          ...(msg.data.error_message !== undefined ? { error_message: String(msg.data.error_message || "") } : {}),
          ...(msg.data.proxy_exit_ip !== undefined ? { proxy_exit_ip: String(msg.data.proxy_exit_ip || "") } : {}),
          ...(msg.data.proxy_country !== undefined ? { proxy_country: String(msg.data.proxy_country || "") } : {}),
          ...(msg.data.outputs_count !== undefined ? { outputs_count: Number(msg.data.outputs_count || 0) } : {}),
          ...(msg.data.saved_credentials_count !== undefined
            ? { saved_credentials_count: Number(msg.data.saved_credentials_count || 0) }
            : {}),
          ...(msg.data.trigger_kind ? { trigger_kind: String(msg.data.trigger_kind) } : {}),
          ...(msg.data.ended_at ? { ended_at: Number(msg.data.ended_at) } : {}),
          ...(msg.data.duration_ms ? { duration_ms: Number(msg.data.duration_ms) } : {}),
        };
        if (eid && eid === currentExecIdRef.current) {
          // Flush any pending throttled tail logs immediately before marking completion/failure.
          if (logFlushTimerRef.current !== null) {
            window.clearTimeout(logFlushTimerRef.current);
            logFlushTimerRef.current = null;
          }
          if (logFlushRafRef.current !== null) {
            window.cancelAnimationFrame(logFlushRafRef.current);
            logFlushRafRef.current = null;
          }
          if (pendingLogChunksRef.current.length > 0) {
            const tailBatch = pendingLogChunksRef.current;
            pendingLogChunksRef.current = [];
            setLogChunks((prev) => {
              const next = [...prev, ...tailBatch];
              return next.length > 4000 ? next.slice(next.length - 3000) : next;
            });
          }
          setCurrentExec((prev) => (prev && prev.id === eid ? { ...prev, ...patchStatus } : prev));
        } else if (eid) {
          pruneBuffer();
          const cur = wsBufferRef.current.get(eid) ?? { logs: [], updatedAt: Date.now() };
          cur.status = { ...(cur.status ?? {}), ...patchStatus };
          cur.updatedAt = Date.now();
          wsBufferRef.current.set(eid, cur);
        }
        if (sid && st) {
          setSources((prev) =>
            prev.map((s) => (s.id === sid ? { ...s, last_run_status: st, last_run_at: Date.now() / 1000 } : s))
          );
          if (sid === selectedIdRef.current && st !== "running") {
            const reqSeq = ++execListSeqRef.current;
            get<{ executions?: SourceExecution[] }>(`/api/sources/${encodeURIComponent(sid)}/executions?limit=25`)
              .then((d) => {
                if (reqSeq === execListSeqRef.current && selectedIdRef.current === sid) {
                  setExecutions(d?.executions ?? []);
                }
              })
              .catch(() => {});
          }
        }
      }
    });
  }, []);

  // Flush queued logs on tab resume & clean up any queued rAF flush on unmount
  useEffect(() => {
    const onVisible = () => {
      if (document.hidden) return;
      if (logFlushTimerRef.current !== null) {
        window.clearTimeout(logFlushTimerRef.current);
        logFlushTimerRef.current = null;
      }
      if (logFlushRafRef.current !== null) {
        window.cancelAnimationFrame(logFlushRafRef.current);
        logFlushRafRef.current = null;
      }
      if (pendingLogChunksRef.current.length > 0) {
        const batch = pendingLogChunksRef.current;
        pendingLogChunksRef.current = [];
        setLogChunks((prev) => {
          const next = [...prev, ...batch];
          return next.length > 4000 ? next.slice(next.length - 3000) : next;
        });
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      if (logFlushTimerRef.current !== null) {
        window.clearTimeout(logFlushTimerRef.current);
        logFlushTimerRef.current = null;
      }
      if (logFlushRafRef.current !== null) {
        window.cancelAnimationFrame(logFlushRafRef.current);
        logFlushRafRef.current = null;
      }
    };
  }, []);

  // Debounced live AST parameter inspection inside Create/Edit modal
  useEffect(() => {
    if (!editor || !editor.code.trim()) {
      setEditorSchema(null);
      return;
    }
    let alive = true;
    const timer = window.setTimeout(() => {
      post<SourceParamsSchema>("/api/sources/inspect-params", {
        code: editor.code,
        language: editor.language,
      })
        .then((schema) => {
          if (alive) setEditorSchema(schema);
        })
        .catch(() => {
          if (alive) setEditorSchema(null);
        });
    }, 320);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [editor?.code, editor?.language]);

  const regionOptions = useMemo(() => {
    const norm = proxyRegion.trim().toLowerCase() || "any";
    const exists = PROXY_REGIONS.some((r) => r.value === norm);
    return exists
      ? PROXY_REGIONS
      : [...PROXY_REGIONS, { value: norm, label: () => norm.toUpperCase() }];
  }, [proxyRegion]);

  const scheduledCount = useMemo(
    () => sources.filter((s) => Boolean(s.schedule_enabled)).length,
    [sources]
  );

  const visibleSources = useMemo(
    () => (scheduledOnly ? sources.filter((s) => Boolean(s.schedule_enabled)) : sources),
    [sources, scheduledOnly]
  );

  useEffect(() => {
    if (!scheduledOnly) return;
    if (selectedId && visibleSources.some((s) => s.id === selectedId)) return;
    setSelectedId(visibleSources[0]?.id ?? "");
  }, [scheduledOnly, visibleSources, selectedId]);

  const sortedFilteredVaultEntries = useMemo(() => {
    const targetSite = (detail?.site || "").trim().toLowerCase();
    const q = vaultQuery.trim().toLowerCase();
    const filtered = q
      ? vaultEntries.filter((e) => {
          const hay = `${e.site || ""} ${e.label || ""} ${e.account || ""} ${e.note || ""} ${e.id}`.toLowerCase();
          return hay.includes(q);
        })
      : vaultEntries;
    if (!targetSite) return filtered;
    return [...filtered].sort((a, b) => {
      const aMatch = (a.site || "").trim().toLowerCase().includes(targetSite) ? 0 : 1;
      const bMatch = (b.site || "").trim().toLowerCase().includes(targetSite) ? 0 : 1;
      return aMatch - bMatch;
    });
  }, [vaultEntries, vaultQuery, detail?.site]);

  const filteredLogChunks = useMemo(() => {
    const kw = logKeyword.trim().toLowerCase();
    if (logStreamFilter === "all" && !kw) return logChunks;
    return logChunks.filter((c) => {
      if (logStreamFilter !== "all" && c.stream !== logStreamFilter) return false;
      if (kw && !c.text.toLowerCase().includes(kw)) return false;
      return true;
    });
  }, [logChunks, logStreamFilter, logKeyword]);

  const totalCount = useMemo(() => sites.reduce((sum, s) => sum + (s.count ?? 0), 0), [sites]);
  const isStartingThis = Boolean(detail && startingSourceId === detail.id);
  const isRunning = currentExec?.status === "running";
  const isStoppingCurrent = Boolean(currentExec && stoppingExecId === currentExec.id);
  const detectedParams = detail?.params_schema?.params ?? [];

  const handleRun = async () => {
    if (!detail || isStartingThis || isRunning) return;
    if (detail.executable === false) {
      toast(tr("当前仅支持一键执行 Python / Bash 脚本"), true);
      return;
    }
    if (detail.params_schema?.syntax_error) {
      toast(detail.params_schema.syntax_error, true);
      return;
    }

    const paramsPayload: Record<string, unknown> = {};
    for (const spec of detectedParams) {
      const val = paramValues[spec.name];
      if (spec.type === "bool") {
        paramsPayload[spec.name] = Boolean(val);
      } else {
        const s = typeof val === "string" ? val : "";
        if (spec.multiple) {
          const items = s
            .split(/[\n,，]+/)
            .map((part) => part.trim())
            .filter(Boolean);
          if (items.length > 0) {
            paramsPayload[spec.name] = items;
          } else if (spec.required && (spec.default === null || spec.default === undefined)) {
            toast(tr("请填写必填参数：{0}", spec.cli_flag || spec.env_var || spec.name), true);
            return;
          }
        } else if (s !== "") {
          paramsPayload[spec.name] = s;
        } else if (spec.required && (spec.default === null || spec.default === undefined)) {
          toast(tr("请填写必填参数：{0}", spec.cli_flag || spec.env_var || spec.name), true);
          return;
        }
      }
    }

    const runSourceId = detail.id;
    const effMailDomain = mailProvider === "domain" || mailProvider === "any" ? mailDomain.trim() : "";
    setActiveTab("runner");
    setStartingSourceId(runSourceId);
    try {
      const res = await post<{ execution?: SourceExecution }>(
        `/api/sources/${encodeURIComponent(runSourceId)}/run`,
        {
          params: paramsPayload,
          extra_args: extraArgs.trim(),
          extra_env: parseExtraEnvText(extraEnvText),
          use_proxy: useProxy,
          proxy_region: proxyRegion.trim().toLowerCase() || "any",
          use_mail: useMail,
          mail_provider: mailProvider || "any",
          mail_domain: effMailDomain,
          timeout_sec: timeoutSec,
          vault_ids: selectedVaultIds,
          auto_save_vault: autoSaveVault,
        }
      );
      const exec = res?.execution;
      if (exec && selectedIdRef.current === runSourceId) {
        execReqSeq.current += 1;
        execListSeqRef.current += 1;
        const attached = attachExecutionSnapshot(exec);
        setExecutions((prev) => [attached, ...prev.filter((item) => item.id !== attached.id)].slice(0, 25));
      }
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("启动执行失败"), true);
    } finally {
      setStartingSourceId((cur) => (cur === runSourceId ? "" : cur));
    }
  };

  const handleStop = async () => {
    if (!currentExec || stoppingExecId === currentExec.id) return;
    const stopExecId = currentExec.id;
    setStoppingExecId(stopExecId);
    try {
      const res = await post<{ execution?: SourceExecution }>(
        `/api/sources/executions/${encodeURIComponent(stopExecId)}/stop`
      );
      if (res?.execution && currentExecIdRef.current === stopExecId) {
        setCurrentExec((prev) => (prev && prev.id === stopExecId ? { ...prev, ...res.execution } : prev));
      }
      toast(tr("已发送停止信号"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("停止执行失败"), true);
    } finally {
      setStoppingExecId((cur) => (cur === stopExecId ? "" : cur));
    }
  };

  const openEdit = () => {
    if (!detail) return;
    setEditor({
      id: detail.id,
      site: detail.site || "",
      title: detail.title || "",
      filename: detail.filename || "script.py",
      language: detail.language || "python",
      description: detail.description || "",
      code: detail.code || "",
      tags: (detail.tags ?? []).join(", "),
      default_use_proxy: detail.default_use_proxy !== false,
      default_proxy_region: (detail.default_proxy_region || "any").trim().toLowerCase() || "any",
      default_use_mail: detail.default_use_mail !== false,
      default_mail_provider: (detail.default_mail_provider || "any").trim().toLowerCase() || "any",
      default_mail_domain: detail.default_mail_domain || "",
    });
  };

  const saveSource = async () => {
    if (!editor) return;
    const cleanTitle = editor.title.trim();
    const cleanFile = editor.filename.trim();
    if (!cleanTitle) return toast(tr("请填写源码标题"), true);
    if (!editor.code.trim()) return toast(tr("请填写源码内容"), true);
    const parsedTags = editor.tags
      .split(/[,，、;；]+/)
      .map((t) => t.trim())
      .filter(Boolean);
    const editingId = editor.id;
    setSaving(true);
    try {
      const body = {
        site: editor.site.trim(),
        title: cleanTitle,
        filename: cleanFile,
        language: editor.language,
        description: editor.description.trim(),
        code: editor.code,
        tags: parsedTags,
        default_use_proxy: editor.default_use_proxy,
        default_proxy_region: editor.default_proxy_region.trim().toLowerCase() || "any",
        default_use_mail: editor.default_use_mail,
        default_mail_provider: editor.default_mail_provider || "any",
        default_mail_domain: editor.default_mail_domain.trim(),
      };
      if (editingId) {
        const res = await patch<{ source?: SourceScript }>(`/api/sources/${encodeURIComponent(editingId)}`, body);
        toast(tr("源码已更新"));
        setEditor(null);
        const nextSelected = await loadList();
        if (res?.source && nextSelected === editingId) {
          setDetail(res.source);
          syncRuntimeFromSource(res.source);
        }
      } else {
        const res = await post<{ source?: SourceScript }>("/api/sources", body);
        toast(tr("源码已创建"));
        setEditor(null);
        const createdId = res?.source?.id ?? "";
        if (createdId) pendingSelectRef.current = createdId;
        const nextSelected = await loadList();
        if (createdId && nextSelected !== createdId && (siteFilter || query.trim())) {
          pendingSelectRef.current = createdId;
          listReqSeq.current += 1;
          setSiteFilter("");
          setQuery("");
        }
      }
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("保存失败"), true);
    } finally {
      setSaving(false);
    }
  };

  const removeSource = async () => {
    const target = detail;
    if (!target || deletingSourceId === target.id) return;
    const ok = await confirm({
      title: tr("删除这份源码？"),
      text: tr("{0}（{1}）及其执行历史将被永久删除，无法恢复。", target.title, target.filename),
      okText: tr("删除"),
    });
    if (!ok) return;
    const deleteId = target.id;
    setDeletingSourceId(deleteId);
    try {
      await del(`/api/sources/${encodeURIComponent(deleteId)}`);
      toast(tr("已删除"));
      if (selectedIdRef.current === deleteId) {
        detailReqSeq.current += 1;
        execReqSeq.current += 1;
        execListSeqRef.current += 1;
        selectedIdRef.current = "";
        currentExecIdRef.current = "";
        lastLogSeqRef.current = 0;
        setSelectedId("");
        setDetail(null);
        setExecutions([]);
        setCurrentExec(null);
        setLogChunks([]);
        setParamValues({});
        setRevealedSecrets({});
      }
      await loadList();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("删除失败"), true);
    } finally {
      setDeletingSourceId((cur) => (cur === deleteId ? "" : cur));
    }
  };

  const downloadSource = () => {
    if (!detail) return;
    const blob = new Blob([detail.code || ""], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = detail.filename || "script.py";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const copyCode = async () => {
    if (!detail?.code) return;
    const ok = await copyText(detail.code);
    if (ok) {
      setCopiedCode(true);
      window.setTimeout(() => setCopiedCode(false), 1600);
    } else {
      toast(tr("复制失败"), true);
    }
  };

  const copyLogs = async () => {
    const text = logChunks.map((c) => c.text).join("");
    if (!text) return;
    const ok = await copyText(text);
    if (ok) {
      toast(tr("已复制执行日志"));
    } else {
      toast(tr("复制失败"), true);
    }
  };

  const buildCurrentParamsObject = (): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    for (const spec of detectedParams) {
      const val = paramValues[spec.name];
      if (spec.type === "bool") {
        out[spec.name] = Boolean(val);
      } else if (typeof val === "string" && val !== "") {
        out[spec.name] = spec.multiple
          ? val.split(/[\n,，]+/).map((s) => s.trim()).filter(Boolean)
          : val;
      }
    }
    return out;
  };

  const openScheduleModal = () => {
    if (!detail) return;
    setScheduleEnabled(Boolean(detail.schedule_enabled));
    setScheduleIntervalMin(Math.max(15, Number(detail.schedule_interval_min || 60)));
    setScheduleModalOpen(true);
  };

  const saveSchedule = async () => {
    if (!detail || savingSchedule) return;
    if (scheduleEnabled) {
      for (const spec of detectedParams) {
        if (spec.type === "bool") continue;
        const val = paramValues[spec.name];
        const s = typeof val === "string" ? val.trim() : "";
        if (!s && spec.required && (spec.default === null || spec.default === undefined)) {
          toast(tr("启用定时前请先填写必填参数：{0}", spec.cli_flag || spec.env_var || spec.name), true);
          return;
        }
      }
    }
    const targetId = detail.id;
    setSavingSchedule(true);
    try {
      const res = await patch<{ source?: SourceScript }>(`/api/sources/${encodeURIComponent(targetId)}`, {
        schedule_enabled: scheduleEnabled,
        schedule_interval_min: Math.max(5, Number(scheduleIntervalMin) || 60),
        schedule_params: buildCurrentParamsObject(),
      });
      if (res?.source && selectedIdRef.current === targetId) {
        setDetail(res.source);
      }
      await loadList();
      setScheduleModalOpen(false);
      toast(scheduleEnabled ? tr("已启用定时调度") : tr("已关闭定时调度"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("定时调度保存失败"), true);
    } finally {
      setSavingSchedule(false);
    }
  };

  const loadRevisionCode = async (sourceId: string, revId: string) => {
    const seq = ++revReqSeqRef.current;
    setRevisionDetailLoading(true);
    try {
      const d = await get<{ revision?: SourceRevision }>(
        `/api/sources/${encodeURIComponent(sourceId)}/revisions/${encodeURIComponent(revId)}`
      );
      if (seq !== revReqSeqRef.current || selectedIdRef.current !== sourceId) return;
      if (d?.revision) {
        setActiveRevision(d.revision);
      }
    } catch (err) {
      if (seq !== revReqSeqRef.current) return;
      toast(err instanceof ApiError ? err.detail : tr("读取历史版本失败"), true);
    } finally {
      if (seq === revReqSeqRef.current) setRevisionDetailLoading(false);
    }
  };

  const openRevisionsModal = async () => {
    if (!detail) return;
    const sourceId = detail.id;
    const listSeq = ++revListSeqRef.current;
    revReqSeqRef.current += 1;
    setRevisionsOpen(true);
    setRevisionsLoading(true);
    setRevisionDetailLoading(false);
    setRevisions([]);
    setActiveRevision(null);
    try {
      const d = await get<{ revisions?: SourceRevision[] }>(
        `/api/sources/${encodeURIComponent(sourceId)}/revisions?limit=25`
      );
      if (listSeq !== revListSeqRef.current || selectedIdRef.current !== sourceId) return;
      const list = listOf<SourceRevision>(d, ["revisions"]);
      setRevisions(list);
      setRevisionsLoading(false);
      if (list[0]) {
        await loadRevisionCode(sourceId, list[0].id);
      }
    } catch (err) {
      if (listSeq !== revListSeqRef.current) return;
      toast(err instanceof ApiError ? err.detail : tr("读取版本记录失败"), true);
    } finally {
      if (listSeq === revListSeqRef.current) setRevisionsLoading(false);
    }
  };

  const restoreRevision = async () => {
    if (!detail || !activeRevision || restoringRevId) return;
    const ok = await confirm({
      title: tr("回滚到历史版本 v{0}？", activeRevision.version),
      text: tr("当前版本代码会自动备份为一条新的历史快照，随后回滚为 v{0} 的代码内容。", activeRevision.version),
      okText: tr("确认回滚"),
    });
    if (!ok) return;
    const sourceId = detail.id;
    const revId = activeRevision.id;
    setRestoringRevId(revId);
    try {
      const res = await post<{ source?: SourceScript }>(
        `/api/sources/${encodeURIComponent(sourceId)}/revisions/${encodeURIComponent(revId)}/restore`,
        {}
      );
      if (res?.source && selectedIdRef.current === sourceId) {
        setDetail(res.source);
        syncRuntimeFromSource(res.source);
      }
      await loadList();
      setRevisionsOpen(false);
      toast(tr("已回滚到历史版本 v{0}", activeRevision.version));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("版本回滚失败"), true);
    } finally {
      setRestoringRevId("");
    }
  };

  const exportExecutionOutputs = async (format: "json" | "csv") => {
    if (!currentExec || exportingOutputs) return;
    const execId = currentExec.id;
    const exportFilename = detail?.filename || currentExec.filename || "output";
    const expectedCount = currentExec.outputs_count ?? 0;
    setExportingOutputs(true);
    try {
      let rows = currentExec.outputs;
      if (!Array.isArray(rows) || rows.length === 0 || rows.length < expectedCount) {
        const d = await get<{ execution?: SourceExecution }>(
          `/api/sources/executions/${encodeURIComponent(execId)}`
        );
        rows = d?.execution?.outputs ?? [];
        if (d?.execution && currentExecIdRef.current === execId) {
          setCurrentExec((prev) => (prev && prev.id === execId ? { ...prev, outputs: rows } : prev));
        }
      }
      if (!rows || rows.length === 0) {
        toast(tr("当前执行暂无结构化产出数据"), true);
        return;
      }
      const content =
        format === "json" ? JSON.stringify(rows, null, 2) : serializeOutputsCsv(rows);
      const mime =
        format === "json" ? "application/json;charset=utf-8" : "text/csv;charset=utf-8";
      const blob = new Blob([content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${exportFilename.replace(/\.[^.]+$/, "")}-${execId}.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast(tr("已导出 {0} 条产出记录（{1}）", rows.length, format.toUpperCase()));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("导出产出数据失败"), true);
    } finally {
      setExportingOutputs(false);
    }
  };

  const downloadLogs = () => {
    const text = filteredLogChunks.map((c) => c.text).join("");
    if (!text) return;
    const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(detail?.filename || "source").replace(/\.[^.]+$/, "")}-${currentExec?.id || "run"}.log`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const askAiToDiagnose = () => {
    if (!detail || !currentExec) return;
    const rawLog = logChunks.map((c) => c.text).join("") || currentExec.log_text || "";
    const tailLines = rawLog.trim().split(/\r?\n/).slice(-40).join("\n").slice(-3000);
    const exitPart =
      currentExec.exit_code !== null && currentExec.exit_code !== undefined
        ? ` (exit=${currentExec.exit_code})`
        : "";
    const prompt = [
      tr("请帮我诊断并修复源码管理中的脚本执行故障："),
      tr("- 源码 ID: `{0}`", detail.id),
      tr("- 标题 / 文件: {0} (`{1}`)", detail.title, detail.filename),
      tr("- 关联站点: {0}", detail.site || tr("通用")),
      tr("- 执行状态: {0}{1}", currentExec.status, exitPart),
      ...(currentExec.error_message ? [tr("- 错误摘要: {0}", currentExec.error_message)] : []),
      "",
      tr("最近执行日志尾部："),
      "```text",
      tailLines || tr("(无日志输出)"),
      "```",
      "",
      tr('请先读取原脚本代码定位根因，在沙盒内验证修复后，通过 `source_propose_code` 传入 `source_id="{0}"` 原地提交升级提案。', detail.id),
    ].join("\n");
    useUi.getState().startNewRunWithDraft(prompt);
    toast(tr("已携带报错日志生成诊断草稿，可直接发送给 AI 修复"));
  };

  const handleTerminalScroll = () => {
    const el = terminalRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 36;
    setPinnedBottom(nearBottom);
  };

  const localeKey = useLocaleKey();
  const openNewSource = useCallback(() => {
    const curSite = siteFilterRef.current;
    setEditor(emptyEditor(curSite === "通用" ? "" : curSite));
  }, []);

  const topbarActions = useMemo(
    () => (
      <>
        <IconButton label={tr("刷新源码列表")} size="sm" onClick={() => void loadList()}>
          <RefreshCw size={13} strokeWidth={1.7} />
        </IconButton>
        <Button size="sm" onClick={() => setImportOpen(true)}>
          <Upload size={13} strokeWidth={1.8} />
          {tr("导入源码")}
        </Button>
        <Button size="sm" variant="primary" onClick={openNewSource}>
          <FilePlus2 size={13} strokeWidth={1.8} />
          {tr("新建源码")}
        </Button>
      </>
    ),
    [loadList, openNewSource, localeKey]
  );

  useTopbarSlot({
    actions: topbarActions,
  });

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[284px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[minmax(0,clamp(140px,36dvh,340px))_minmax(0,1fr)]">
      <aside
        className="flex min-h-0 min-w-0 flex-col border-r border-[var(--jh-line)] bg-[var(--jh-sidebar)] max-[980px]:border-r-0 max-[980px]:border-b"
        aria-label={tr("源码列表")}
      >
        <div className="flex flex-none flex-col gap-1.5 border-b border-[var(--jh-line)] p-2.5">
          <div className="relative">
            <Search size={12} className="pointer-events-none absolute top-1/2 left-2 -translate-y-1/2 text-tx3" />
            <Input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={tr("搜索标题、文件名或标签…")}
              aria-label={tr("搜索标题、文件名或标签…")}
              className="h-[30px] pl-7 text-[11.5px] max-sm:h-9"
            />
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={() => setScheduledOnly(false)}
              className={cn(
                "inline-flex h-[26px] shrink-0 items-center whitespace-nowrap rounded-md border px-2 text-[10.5px] transition-colors",
                !scheduledOnly
                  ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-medium text-accent"
                  : "border-line text-tx3 hover:text-tx"
              )}
            >
              {tr("全部 ({0})", sources.length)}
            </button>
            <button
              type="button"
              onClick={() => setScheduledOnly(true)}
              className={cn(
                "inline-flex h-[26px] shrink-0 items-center gap-1 whitespace-nowrap rounded-md border px-2 text-[10.5px] transition-colors",
                scheduledOnly ? "border-teal/45 bg-teal/12 font-medium text-teal" : "border-line text-tx3 hover:text-tx"
              )}
            >
              <Clock size={10} />
              {tr("定时运行 ({0})", scheduledCount)}
            </button>
          </div>
          <Select
            className="w-full min-w-0"
            size="xs"
            value={siteFilter}
            onChange={setSiteFilter}
            options={[
              { value: "", label: `${tr("全部站点")} · ${totalCount}` },
              ...sites.map((s) => ({ value: s.site, label: `${formatSiteLabel(s.site)} · ${s.count}` })),
            ]}
            ariaLabel={tr("筛选站点…")}
          />
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-2">
            {loading && <p className="p-2 text-[11px] text-tx3">{tr("正在读取源码列表…")}</p>}
            {!loading && !visibleSources.length && (
              <EmptyState
                compact
                className="py-4"
                icon={scheduledOnly ? Clock : Code2}
                title={scheduledOnly ? tr("暂无定时运行脚本") : tr("暂无源码")}
                desc={scheduledOnly ? tr("点击任意脚本右上角的「定时」即可配置自动周期执行。") : tr("可点击右上角「新建源码」，或在对话中明确要求 AI 将完整脚本交付到源码管理。")}
              >
                {!scheduledOnly && (
                  <div className="flex flex-wrap items-center justify-center gap-1.5">
                    <Button size="sm" onClick={() => setImportOpen(true)}>
                      <Upload size={12} />
                      {tr("导入源码")}
                    </Button>
                    <Button size="sm" variant="primary" onClick={() => setEditor(emptyEditor())}>
                      <FilePlus2 size={12} />
                      {tr("新建源码")}
                    </Button>
                  </div>
                )}
              </EmptyState>
            )}
            {visibleSources.map((item) => {
              const active = item.id === selectedId;
              const dotCls =
                item.last_run_status === "running"
                  ? "bg-accent animate-pulse"
                  : item.last_run_status === "succeeded"
                  ? "bg-teal"
                  : item.last_run_status === "failed"
                  ? "bg-danger"
                  : item.last_run_status === "stopped" || item.last_run_status === "timeout"
                  ? "bg-amber"
                  : "bg-tx3/35";
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => {
                    pendingSelectRef.current = "";
                    focusSeqRef.current += 1;
                    setSelectedId(item.id);
                  }}
                  className={cn(
                    "mb-1 block w-full rounded-[9px] border px-2.5 py-2 text-left transition-colors",
                    active
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)]"
                      : "border-[var(--jh-line)] bg-[var(--jh-elevated)] hover:border-[var(--jh-line-strong)] hover:bg-[var(--jh-hover)]"
                  )}
                >
                  <div className="flex items-center gap-1.5">
                    <span className={cn("h-1.5 w-1.5 shrink-0 rounded-full", dotCls)} title={statusLabel(item.last_run_status)} />
                    <b className="min-w-0 flex-1 truncate text-[11.5px] font-medium text-tx">{item.title}</b>
                    <span className="shrink-0 rounded bg-panel2 px-1.5 py-0.5 font-mono text-[9px] text-tx3">
                      {LANG_LABELS[item.language] ?? item.language}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center gap-1.5 font-mono text-[10px] text-tx3">
                    <span className="min-w-0 flex-1 truncate">{item.filename}</span>
                    {typeof item.params_count === "number" && (
                      <span className="shrink-0 rounded bg-accent/8 px-1 py-0.5 text-[9px] text-accent">
                        {tr("{0} 参数", item.params_count)}
                      </span>
                    )}
                  </div>
                  <div className="mt-1 flex items-center gap-1.5 text-[9.5px] text-tx3">
                    <span className="truncate">{formatSiteLabel(item.site)}</span>
                    {item.schedule_enabled && (
                      <span
                        className="shrink-0 rounded bg-teal/12 px-1 py-px font-mono text-[8.5px] text-teal"
                        title={item.next_run_at ? tr("下次运行：{0}", fmtRelative(item.next_run_at)) : undefined}
                      >
                        {tr("定时 {0}m", item.schedule_interval_min || 60)}
                        {item.next_run_at ? ` · ${fmtRelative(item.next_run_at)}` : ""}
                      </span>
                    )}
                    <span className="ml-auto font-mono">{fmtDay(item.updated_at)}</span>
                  </div>
                </button>
              );
            })}
          </div>
      </aside>

      <section className="min-h-0 min-w-0 overflow-y-auto">
        <div className="mx-auto flex w-full max-w-[1040px] flex-col gap-3 px-4 py-4 max-sm:px-3">
          {error && (
            <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
              {error}
              <button type="button" className="ml-2 underline" onClick={loadList}>
                {tr("重试")}
              </button>
            </div>
          )}
          {!detail && !detailLoading && (
            <div className="jh-surface grid place-items-center rounded-[11px] px-4 py-16">
              <EmptyState
                icon={Code2}
                title={tr("选择一份源码开始管理或执行")}
                desc={tr("系统会自动静态解析脚本的 CLI 参数与环境变量，默认接入系统代理池与系统邮箱池。")}
              />
            </div>
          )}

          {detailLoading && !detail && (
            <div className="jh-surface grid place-items-center rounded-[11px] px-4 py-16 text-[11px] text-tx3">{tr("正在读取源码详情…")}</div>
          )}

          {detail && (
            <>
              {/* Detail Header Card */}
              <div className="jh-surface flex flex-col rounded-[11px]">
                <div className="flex flex-col gap-2.5 p-4">
                  <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
                    <div className="flex min-w-0 flex-1 flex-col gap-1">
                      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                        <h3 className="min-w-0 max-w-full truncate text-[14px] font-semibold tracking-[-.01em] text-tx" title={detail.title}>
                          {detail.title}
                        </h3>
                        <Pill tone="idle">v{detail.version}</Pill>
                        <Pill tone="accent">{LANG_LABELS[detail.language] ?? detail.language}</Pill>
                        {detail.schedule_enabled && (
                          <Pill tone="ok">
                            <Clock size={10} />
                            {tr("每 {0}m", detail.schedule_interval_min || 60)}
                          </Pill>
                        )}
                      </div>
                      {detail.description ? (
                        <p className="text-[11px] leading-relaxed text-tx3" title={detail.description}>
                          {detail.description}
                        </p>
                      ) : null}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {detail.site && detail.site !== "通用" && (
                        <>
                          <Button size="sm" onClick={() => useUi.getState().openSiteIn("docs", detail.site)}>
                            <FileText size={12} strokeWidth={1.7} />
                            {tr("同站文档")}
                          </Button>
                          <Button size="sm" onClick={() => useUi.getState().openSiteIn("vault", detail.site)}>
                            <KeyRound size={12} strokeWidth={1.7} />
                            {tr("同站凭据")}
                          </Button>
                        </>
                      )}
                      {isRunning ? (
                        <Button size="sm" variant="danger" onClick={() => void handleStop()} disabled={isStoppingCurrent}>
                          <Square size={11} strokeWidth={2} />
                          {isStoppingCurrent ? tr("停止中…") : tr("停止执行")}
                        </Button>
                      ) : (
                        <button
                          type="button"
                          onClick={() => void handleRun()}
                          disabled={isStartingThis || detail.executable === false}
                          title={detail.executable === false ? tr("当前仅支持一键执行 Python / Bash 脚本") : undefined}
                          className="inline-flex h-7 shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md border border-transparent bg-[var(--jh-emerald)] px-2.5 text-[11px] font-semibold text-[color:var(--jh-emerald-fg)] shadow-[var(--jh-btn-shadow)] transition-[filter,transform] duration-150 hover:brightness-105 active:translate-y-px disabled:pointer-events-none disabled:opacity-45"
                        >
                          {isStartingThis ? <Loader2 size={12} className="animate-spin" /> : <Play size={12} strokeWidth={2} />}
                          {isStartingThis ? tr("启动中…") : tr("一键执行")}
                        </button>
                      )}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {detail.runtime_hints?.uses_jinghong_runtime && <Pill tone="ok">jinghong_runtime</Pill>}
                    {detail.tags?.slice(0, 5).map((tag) => (
                      <span key={tag} className="rounded border border-line bg-panel2 px-1.5 py-0.5 font-mono text-[9.5px] text-tx2">
                        #{tag}
                      </span>
                    ))}
                    <span className="flex-1" />
                    <IconButton label={tr("编辑")} size="sm" onClick={openEdit}>
                      <Pencil size={13} strokeWidth={1.7} />
                    </IconButton>
                    {detail.executable !== false && (
                      <IconButton label={tr("定时")} size="sm" onClick={openScheduleModal} data-testid="source-schedule-btn">
                        <Clock size={13} strokeWidth={1.7} />
                      </IconButton>
                    )}
                    <IconButton label={tr("历史版本")} size="sm" onClick={() => void openRevisionsModal()} data-testid="source-revisions-btn">
                      <History size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton label={tr("下载源码")} size="sm" onClick={downloadSource}>
                      <Download size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton
                      label={tr("删除源码")}
                      size="sm"
                      onClick={() => void removeSource()}
                      disabled={deletingSourceId === detail.id}
                      className="hover:text-danger disabled:opacity-45"
                    >
                      <Trash2 size={13} strokeWidth={1.7} />
                    </IconButton>
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-2 border-t border-[var(--jh-line)] px-4 py-2">
                  <div role="tablist" aria-label={tr("源码视图切换")} className="inline-flex items-center gap-1.5">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={activeTab === "runner"}
                      onClick={() => setActiveTab("runner")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-[7px] border px-2.5 text-[11px] font-medium transition-colors",
                        activeTab === "runner"
                          ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                          : "border-transparent text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                      )}
                    >
                      <Terminal size={12} strokeWidth={1.7} />
                      {tr("运行台")}
                      <span className="font-mono text-[10px] opacity-85">({detectedParams.length})</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={activeTab === "batch"}
                      onClick={() => setActiveTab("batch")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-[7px] border px-2.5 text-[11px] font-medium transition-colors",
                        activeTab === "batch"
                          ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                          : "border-transparent text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                      )}
                    >
                      <Layers size={12} strokeWidth={1.7} />
                      {bilingual("批量作业", "Batch Jobs")}
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={activeTab === "cron"}
                      onClick={() => setActiveTab("cron")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-[7px] border px-2.5 text-[11px] font-medium transition-colors",
                        activeTab === "cron"
                          ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                          : "border-transparent text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                      )}
                    >
                      <Clock size={12} strokeWidth={1.7} />
                      {bilingual("Cron 定时", "Cron")}
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={activeTab === "code"}
                      onClick={() => setActiveTab("code")}
                      className={cn(
                        "inline-flex h-7 items-center gap-1.5 rounded-[7px] border px-2.5 text-[11px] font-medium transition-colors",
                        activeTab === "code"
                          ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                          : "border-transparent text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                      )}
                    >
                      <Code2 size={12} strokeWidth={1.7} />
                      {tr("源码预览")}
                      <span className="font-mono text-[10px] opacity-75">{detail.code_lines ?? 0}L</span>
                    </button>
                  </div>
                  <span className="flex-1" />
                  {currentExec && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Pill tone={statusTone(currentExec.status)}>
                        {currentExec.status === "running" && <Loader2 size={10} className="animate-spin" />}
                        {statusLabel(currentExec.status)}
                        <SourceElapsedBadge
                          status={currentExec.status}
                          startedAt={currentExec.started_at}
                          exitCode={currentExec.exit_code}
                        />
                      </Pill>
                      {currentExec.proxy_exit_ip && (
                        <Pill tone="idle">
                          <Globe size={10} />
                          {currentExec.proxy_country ? `${currentExec.proxy_country} ` : ""}
                          {currentExec.proxy_exit_ip}
                        </Pill>
                      )}
                      {(currentExec.saved_credentials_count ?? 0) > 0 && (
                        <Pill tone="ok">
                          <KeyRound size={10} />
                          {tr("凭据 +{0}", currentExec.saved_credentials_count ?? 0)}
                        </Pill>
                      )}
                      {(currentExec.outputs_count ?? 0) > 0 && (
                        <>
                          <Button
                            size="sm"
                            className="h-[22px] px-2 text-[10px]"
                            onClick={() => void exportExecutionOutputs("json")}
                            disabled={exportingOutputs}
                          >
                            <Download size={10.5} />
                            {tr("导出 JSON ({0})", currentExec.outputs_count ?? 0)}
                          </Button>
                          <Button
                            size="sm"
                            className="h-[22px] px-2 text-[10px]"
                            onClick={() => void exportExecutionOutputs("csv")}
                            disabled={exportingOutputs}
                          >
                            <Download size={10.5} />
                            CSV
                          </Button>
                        </>
                      )}
                      {(currentExec.status === "failed" || currentExec.status === "timeout") && (
                        <Button
                          size="sm"
                          variant="primary"
                          className="h-[22px] px-2 text-[10px]"
                          onClick={askAiToDiagnose}
                          data-testid="source-ai-diagnose-btn"
                        >
                          <Sparkles size={10.5} />
                          {tr("交给 AI 诊断修复")}
                        </Button>
                      )}
                    </div>
                  )}
                </div>
              </div>

              {activeTab === "runner" ? (
                <div className="flex min-w-0 flex-col gap-3">
                  {detail.params_schema?.syntax_error && (
                    <div className="flex items-center gap-2 rounded-md border border-danger/35 bg-danger/10 px-3 py-2 text-[11px] text-danger">
                      <AlertTriangle size={14} className="shrink-0" />
                      <span>{detail.params_schema.syntax_error}</span>
                    </div>
                  )}

                  {currentExec?.error_message && (
                    <div role="alert" className="flex items-center gap-2 rounded-md border border-danger/35 bg-danger/10 px-3 py-2 text-[11px] text-danger">
                      <AlertTriangle size={14} className="shrink-0" />
                      <span>{currentExec.error_message}</span>
                    </div>
                  )}

                  {detail.executable === false && (
                    <div className="flex items-center gap-2 rounded-md border border-amber/35 bg-amber/10 px-3 py-2 text-[11px] text-amber">
                      <AlertTriangle size={14} className="shrink-0" />
                      <span>{tr("当前沙盒仅支持直接运行 Python / Bash 脚本，此文件可查看、编辑或下载使用。")}</span>
                    </div>
                  )}

                  <div className="grid min-w-0 grid-cols-1 items-start gap-3 lg:grid-cols-2">
                  {/* System Proxy & Mailbox Runtime Bar (Defaults ON) */}
                  <div className="jh-surface min-w-0 rounded-[11px] p-3">
                    <div className="mb-2 flex flex-wrap items-center gap-2">
                      <span className="text-[11.5px] font-semibold text-tx">{tr("运行环境")}</span>
                      <span className="flex-1" />
                      <span className="text-[10px] text-teal">{tr("隔离")}</span>
                    </div>
                    <p className="mb-2 text-[10px] leading-relaxed text-tx3">
                      {tr("自动注入 HTTP(S)_PROXY 与 jinghong_runtime 运行环境桥接")}
                    </p>
                    <div className="flex flex-col gap-2">
                      {/* System Proxy Toggle */}
                      <div className="flex flex-col gap-1.5 rounded-md border border-line bg-panel/60 px-2.5 py-2">
                        <div className="flex items-center gap-2">
                          <Globe size={13} className="shrink-0 text-accent" />
                          <span className="flex-1 text-[11px] font-medium text-tx">{tr("使用系统代理池")}</span>
                          <Switch on={useProxy} onToggle={() => setUseProxy((v) => !v)} label={tr("使用系统代理池")} />
                        </div>
                        {useProxy && (
                          <div className="flex items-center gap-2 pt-0.5">
                            <span className="text-[10px] text-tx3">{tr("出口地区")}</span>
                            <Select
                              value={proxyRegion}
                              onChange={setProxyRegion}
                              ariaLabel={tr("出口地区")}
                              size="sm"
                              className="flex-1"
                              options={regionOptions.map((r) => ({ value: r.value, label: r.label() }))}
                            />
                          </div>
                        )}
                      </div>

                      {/* System Mailbox Toggle */}
                      <div className="flex flex-col gap-1.5 rounded-md border border-line bg-panel/60 px-2.5 py-2">
                        <div className="flex items-center gap-2">
                          <Mail size={13} className="shrink-0 text-teal" />
                          <span className="flex-1 text-[11px] font-medium text-tx">{tr("使用系统邮箱池")}</span>
                          <Switch on={useMail} onToggle={() => setUseMail((v) => !v)} label={tr("使用系统邮箱池")} />
                        </div>
                        {useMail && (
                          <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                            <Select
                              value={mailProvider}
                              onChange={(next) => {
                                setMailProvider(next);
                                if (next !== "domain" && next !== "any") setMailDomain("");
                              }}
                              ariaLabel={tr("系统邮箱通道")}
                              size="sm"
                              className="min-w-[120px] flex-1"
                              options={MAIL_PROVIDERS.map((p) => ({ value: p.value, label: p.label() }))}
                            />
                            {(mailProvider === "domain" || mailProvider === "any") && (
                              <Input
                                value={mailDomain}
                                onChange={(e) => setMailDomain(e.target.value)}
                                placeholder={tr("限定域名（可选）")}
                                aria-label={tr("限定域名（可选）")}
                                className="h-7 min-w-[120px] flex-1 text-[11px]"
                              />
                            )}
                          </div>
                        )}
                      </div>

                      {/* Vault Credential Bridge Controls */}
                      <div className="flex flex-col gap-1.5 rounded-md border border-line bg-panel/60 px-2.5 py-2">
                        <div className="flex items-center gap-2">
                          <KeyRound size={13} className="shrink-0 text-amber" />
                          <span className="flex-1 text-[11px] font-medium text-tx">{tr("产出凭据直存保险库")}</span>
                          {detail.runtime_hints?.uses_vault_save && (
                            <span className="rounded bg-emerald-500/12 px-1.5 py-0.5 font-mono text-[9.5px] text-emerald-400">
                              save_credential
                            </span>
                          )}
                          <Switch
                            on={autoSaveVault}
                            onToggle={() => setAutoSaveVault((v) => !v)}
                            label={tr("产出凭据直存保险库")}
                          />
                        </div>
                        <span className="text-[10px] text-tx3">
                          {autoSaveVault
                            ? tr("脚本调用 save_credential 时直接加密入库（日志自动脱敏）")
                            : tr("默认生成待审批凭据提案，确认后再入库")}
                        </span>
                        {autoSaveVault && !detail.runtime_hints?.uses_vault_save && (
                          <span className="text-[10px] text-amber">
                            {tr("当前脚本未调用 jinghong_runtime.save_credential()，开启后不会自动入库")}
                          </span>
                        )}
                      </div>

                      {/* Scoped Vault Read Authorization */}
                      <div className="flex flex-col gap-1.5 rounded-md border border-line bg-panel/60 px-2.5 py-2">
                        <div className="flex items-center gap-2">
                          <KeyRound size={13} className="shrink-0 text-accent" />
                          <span className="flex-1 text-[11px] font-medium text-tx">
                            {tr("授权读取保险库条目")}
                            {selectedVaultIds.length > 0 ? ` (${selectedVaultIds.length})` : ""}
                          </span>
                          <button
                            type="button"
                            onClick={() => setShowVaultPicker((v) => !v)}
                            className="rounded border border-line bg-bg px-2 py-0.5 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx"
                          >
                            {showVaultPicker ? tr("收起") : tr("选择条目")}
                          </button>
                        </div>
                        {showVaultPicker ? (
                          vaultEntries.length === 0 ? (
                            <span className="text-[10px] text-tx3">{tr("当前保险库暂无可授权条目")}</span>
                          ) : (
                            <div className="flex flex-col gap-1.5 pt-0.5">
                              <div className="flex items-center gap-1.5">
                                <Input
                                  value={vaultQuery}
                                  onChange={(e) => setVaultQuery(e.target.value)}
                                  placeholder={tr("搜索站点、标签或账号…")}
                                  aria-label={tr("搜索保险库条目")}
                                  className="h-6 flex-1 text-[10.5px]"
                                />
                                <span className="shrink-0 font-mono text-[9.5px] text-tx3">
                                  {sortedFilteredVaultEntries.length}/{vaultEntries.length}
                                </span>
                              </div>
                              <div className="flex max-h-28 flex-wrap gap-1 overflow-auto">
                                {sortedFilteredVaultEntries.length === 0 ? (
                                  <span className="text-[10px] text-tx3">{tr("没有匹配的保险库条目")}</span>
                                ) : (
                                  sortedFilteredVaultEntries.map((entry) => {
                                    const checked = selectedVaultIds.includes(entry.id);
                                    const siteMatched =
                                      Boolean(detail?.site) &&
                                      (entry.site || "").trim().toLowerCase().includes((detail?.site || "").trim().toLowerCase());
                                    return (
                                      <button
                                        key={entry.id}
                                        type="button"
                                        onClick={() =>
                                          setSelectedVaultIds((prev) =>
                                            prev.includes(entry.id)
                                              ? prev.filter((id) => id !== entry.id)
                                              : [...prev, entry.id]
                                          )
                                        }
                                        className={cn(
                                          "inline-flex max-w-[220px] items-center gap-1 truncate rounded border px-1.5 py-0.5 text-[10px] transition-colors",
                                          checked
                                            ? "border-accent/50 bg-accent/14 font-medium text-accent"
                                            : siteMatched
                                            ? "border-teal/40 bg-teal/8 text-tx hover:border-teal/65"
                                            : "border-line bg-bg/70 text-tx2 hover:border-line-strong"
                                        )}
                                        title={`${entry.site ? `[${entry.site}] ` : ""}${entry.label || entry.account || entry.id}`}
                                      >
                                        <span className="truncate">
                                          {entry.site ? `${entry.site}: ` : ""}
                                          {entry.label || entry.account || entry.id}
                                        </span>
                                      </button>
                                    );
                                  })
                                )}
                              </div>
                            </div>
                          )
                        ) : (
                          <span className="text-[10px] text-tx3">
                            {selectedVaultIds.length > 0
                              ? tr("已授权 {0} 条，仅本轮脚本可读取且输出自动脱敏", selectedVaultIds.length)
                              : tr("未授权任何条目（最小权限隔离）")}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>

                  {/* Dynamic Discovered Parameters Form */}
                  <div className="jh-surface min-w-0 rounded-[11px] p-3">
                    <div className="mb-2 flex flex-wrap items-center gap-2">
                      <span className="text-[11.5px] font-semibold text-tx">{tr("运行参数")}</span>
                      <Pill tone="idle">{tr("共 {0} 项", detectedParams.length)}</Pill>
                      <span className="flex-1" />
                      <div className="flex items-center gap-1.5 text-[10.5px] text-tx3">
                        <span>{tr("超时")}</span>
                        <Select
                          value={String(timeoutSec)}
                          onChange={(v) => setTimeoutSec(Number(v))}
                          ariaLabel={tr("超时")}
                          size="xs"
                          mono
                          className="w-[74px]"
                          options={TIMEOUT_OPTIONS.map((sec) => ({ value: String(sec), label: `${sec}s` }))}
                        />
                      </div>
                    </div>

                    {detectedParams.length === 0 ? (
                      <p className="rounded-md border border-dashed border-line px-3 py-2 text-[11px] text-tx3">
                        {tr("未检测到显式 CLI/环境变量参数，可直接点击「一键执行」运行，或在下方高级选项中附加参数。")}
                      </p>
                    ) : (
                      <div className="flex flex-col gap-2">
                        {detectedParams.map((spec) => {
                          const val = paramValues[spec.name];
                          const isSecret = spec.type === "secret";
                          const shown = Boolean(revealedSecrets[spec.name]);
                          const displayKey = spec.cli_flag || spec.env_var || spec.name;
                          const defDisplay = Array.isArray(spec.default)
                            ? spec.default.join(", ")
                            : spec.default !== null && spec.default !== undefined
                            ? String(spec.default)
                            : "";
                          return (
                            <div
                              key={spec.name}
                              className="flex flex-col gap-1 rounded-md border border-line bg-panel/50 px-2.5 py-2"
                            >
                              <div className="flex flex-wrap items-center gap-1.5">
                                <code className="font-mono text-[11px] font-semibold text-tx">{displayKey}</code>
                                {spec.required && (
                                  <span className="font-mono text-[10px] font-semibold text-danger">*</span>
                                )}
                                <span className="rounded bg-panel2 px-1 py-0.5 font-mono text-[9px] text-tx3">
                                  {spec.kind === "env" ? "ENV" : spec.multiple ? `${spec.type}[]` : spec.type}
                                </span>
                                {spec.system_hint === "proxy" && useProxy && (
                                  <span className="rounded bg-teal/12 px-1 py-0.5 text-[9px] text-teal">
                                    {tr("留空用系统代理")}
                                  </span>
                                )}
                                {spec.system_hint === "mail" && useMail && (
                                  <span className="rounded bg-teal/12 px-1 py-0.5 text-[9px] text-teal">
                                    {tr("留空用系统邮箱")}
                                  </span>
                                )}
                              </div>

                              {spec.type === "bool" ? (
                                <div className="flex items-center gap-2 py-0.5">
                                  <Switch
                                    on={Boolean(val)}
                                    onToggle={() =>
                                      setParamValues((prev) => ({ ...prev, [spec.name]: !Boolean(prev[spec.name]) }))
                                    }
                                    label={displayKey}
                                  />
                                  <span className="text-[11px] text-tx2">
                                    {Boolean(val) ? tr("已启用") : tr("未启用")}
                                  </span>
                                </div>
                              ) : spec.type === "choice" && spec.choices.length > 0 && !spec.multiple ? (
                                <Select
                                  value={typeof val === "string" ? val : ""}
                                  onChange={(v) => setParamValues((prev) => ({ ...prev, [spec.name]: v }))}
                                  ariaLabel={displayKey}
                                  options={[
                                    ...(!spec.required ? [{ value: "", label: tr("（默认）") }] : []),
                                    ...spec.choices.map((c) => ({ value: c, label: c })),
                                  ]}
                                />
                              ) : (
                                <div className="flex items-center gap-1">
                                  <Input
                                    aria-label={displayKey}
                                    autoComplete={isSecret ? "new-password" : "off"}
                                    type={
                                      isSecret
                                        ? shown
                                          ? "text"
                                          : "password"
                                        : !spec.multiple && (spec.type === "int" || spec.type === "float")
                                        ? "number"
                                        : "text"
                                    }
                                    step={
                                      !spec.multiple && spec.type === "float"
                                        ? "any"
                                        : !spec.multiple && spec.type === "int"
                                        ? "1"
                                        : undefined
                                    }
                                    value={typeof val === "string" ? val : ""}
                                    onChange={(e) =>
                                      setParamValues((prev) => ({ ...prev, [spec.name]: e.target.value }))
                                    }
                                    placeholder={
                                      spec.multiple
                                        ? tr("多项用逗号分隔")
                                        : defDisplay
                                        ? tr("默认: {0}", defDisplay)
                                        : spec.required
                                        ? tr("必填")
                                        : tr("可选")
                                    }
                                  />
                                  {isSecret && (
                                    <IconButton
                                      label={shown ? tr("隐藏") : tr("显示")}
                                      onClick={() =>
                                        setRevealedSecrets((prev) => ({ ...prev, [spec.name]: !prev[spec.name] }))
                                      }
                                    >
                                      {shown ? <EyeOff size={13} /> : <Eye size={13} />}
                                    </IconButton>
                                  )}
                                </div>
                              )}
                              {spec.help && <span className="text-[10px] leading-snug text-tx3">{spec.help}</span>}
                            </div>
                          );
                        })}
                      </div>
                    )}

                    {/* Expandable Advanced CLI Args / Custom Env */}
                    <div className="mt-2.5 border-t border-dashed border-line pt-2">
                      <button
                        type="button"
                        onClick={() => setShowAdvanced((v) => !v)}
                        className="inline-flex items-center gap-1 text-[10.5px] text-tx3 hover:text-tx"
                      >
                        {showAdvanced ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                        {tr("高级附加参数（额外 CLI 参数 / 自定义环境变量）")}
                      </button>
                      {showAdvanced && (
                        <div className="mt-2 grid grid-cols-1 gap-2">
                          <label className="flex flex-col gap-1">
                            <span className="text-[10px] text-tx3">{tr("附加命令行参数")}</span>
                            <Input
                              value={extraArgs}
                              onChange={(e) => setExtraArgs(e.target.value)}
                              placeholder={tr("例如：--debug --retry 3")}
                              className="font-mono text-[11px]"
                            />
                          </label>
                          <label className="flex flex-col gap-1">
                            <span className="text-[10px] text-tx3">{tr("自定义环境变量（每行 KEY=VALUE）")}</span>
                            <Textarea
                              rows={2}
                              value={extraEnvText}
                              onChange={(e) => setExtraEnvText(e.target.value)}
                              placeholder={"CUSTOM_FLAG=1\nTARGET_REGION=us"}
                              className="font-mono text-[11px]"
                            />
                          </label>
                        </div>
                      )}
                    </div>
                  </div>
                  </div>

                  {/* Live Real-Time Log Terminal */}
                  <div className="flex h-[min(460px,55dvh)] min-h-[260px] flex-col overflow-hidden rounded-[10px] border border-[var(--jh-terminal-line)] bg-[var(--jh-terminal-bg)] text-[color:var(--jh-terminal-fg)]">
                    <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-[var(--jh-terminal-line)] bg-[color:var(--jh-terminal-line)]/40 px-3 py-1.5 text-[11px]">
                      <Terminal size={12} className="shrink-0 text-teal" />
                      <span className="shrink-0 whitespace-nowrap font-medium text-[color:var(--jh-terminal-fg)]">{tr("实时执行日志")}</span>
                      {currentExec && (
                        <span className="min-w-0 truncate font-mono text-[10px] text-[color:var(--jh-terminal-fg)]/50">{currentExec.id}</span>
                      )}
                      <div className="ml-1 inline-flex items-center gap-0.5 rounded border border-[var(--jh-terminal-line)] bg-[var(--jh-terminal-bg)] p-0.5 text-[9.5px]">
                        {(["all", "stdout", "stderr", "system"] as const).map((st) => (
                          <button
                            key={st}
                            type="button"
                            onClick={() => setLogStreamFilter(st)}
                            className={cn(
                              "rounded px-1.5 py-0.5 transition-colors",
                              logStreamFilter === st
                                ? st === "stderr"
                                  ? "bg-[var(--jh-terminal-err-soft)] text-[var(--jh-terminal-err)]"
                                  : st === "system"
                                  ? "bg-[var(--jh-terminal-sys-soft)] text-[var(--jh-terminal-sys)]"
                                  : "bg-[var(--jh-terminal-line)] text-[var(--jh-terminal-fg)]"
                                : "text-[color:var(--jh-terminal-fg)]/55 hover:text-[color:var(--jh-terminal-fg)]"
                            )}
                          >
                            {st === "all" ? tr("全部") : st}
                          </button>
                        ))}
                      </div>
                      <input
                        value={logKeyword}
                        onChange={(e) => setLogKeyword(e.target.value)}
                        placeholder={tr("筛选日志…")}
                        aria-label={tr("筛选日志关键字")}
                        className="h-5 w-[112px] rounded border border-[var(--jh-terminal-line)] bg-[var(--jh-terminal-bg)] px-1.5 font-mono text-[10px] text-[color:var(--jh-terminal-fg)] placeholder:text-[color:var(--jh-terminal-fg)]/35 outline-none focus:border-accent/60"
                      />
                      <span className="flex-1" />
                      {!pinnedBottom && (
                        <button
                          type="button"
                          onClick={() => {
                            setPinnedBottom(true);
                            if (terminalRef.current) terminalRef.current.scrollTop = terminalRef.current.scrollHeight;
                          }}
                          className="inline-flex items-center gap-1 rounded bg-[var(--jh-terminal-sys-soft)] px-2 py-0.5 text-[10px] font-medium text-[var(--jh-terminal-sys)] hover:bg-[var(--jh-terminal-line)]"
                        >
                          <ArrowDown size={10} />
                          {tr("回到底部")}
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={downloadLogs}
                        disabled={!filteredLogChunks.length}
                        className="inline-flex items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 text-[10px] text-[color:var(--jh-terminal-fg)]/65 hover:bg-[var(--jh-terminal-line)] hover:text-[color:var(--jh-terminal-fg)] disabled:opacity-40"
                      >
                        <Download size={11} />
                        .log
                      </button>
                      <button
                        type="button"
                        onClick={() => void copyLogs()}
                        disabled={!logChunks.length}
                        className="inline-flex items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 text-[10px] text-[color:var(--jh-terminal-fg)]/65 hover:bg-[var(--jh-terminal-line)] hover:text-[color:var(--jh-terminal-fg)] disabled:opacity-40"
                      >
                        <Copy size={11} />
                        {tr("复制日志")}
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          if (logFlushTimerRef.current !== null) {
                            window.clearTimeout(logFlushTimerRef.current);
                            logFlushTimerRef.current = null;
                          }
                          if (logFlushRafRef.current !== null) {
                            window.cancelAnimationFrame(logFlushRafRef.current);
                            logFlushRafRef.current = null;
                          }
                          pendingLogChunksRef.current = [];
                          setLogChunks([]);
                          setLogKeyword("");
                          setLogStreamFilter("all");
                        }}
                        disabled={!logChunks.length || isRunning}
                        className="whitespace-nowrap rounded px-1.5 py-0.5 text-[10px] text-[color:var(--jh-terminal-fg)]/65 hover:bg-[var(--jh-terminal-line)] hover:text-[color:var(--jh-terminal-fg)] disabled:opacity-40"
                      >
                        {tr("清空")}
                      </button>
                    </div>
                    <SourceLogTerminal
                      chunks={filteredLogChunks}
                      hasTotalLogs={logChunks.length > 0}
                      isRunning={isRunning}
                      pinnedBottom={pinnedBottom}
                      terminalRef={terminalRef}
                      onScroll={handleTerminalScroll}
                    />
                  </div>

                  {/* Execution History */}
                  {executions.length > 0 && (
                    <div className="rounded-[9px] border border-line bg-bg/50 p-2.5">
                      <div className="mb-1.5 flex items-center gap-1.5 text-[10.5px] font-medium text-tx2">
                        <History size={12} className="text-tx3" />
                        <span>{tr("最近执行记录")}</span>
                        <span className="font-mono text-[9.5px] text-tx3">({executions.length})</span>
                        {executions.length > 8 && (
                          <button
                            type="button"
                            onClick={() => setShowAllExecs((v) => !v)}
                            className="ml-auto text-[10px] text-accent hover:underline"
                          >
                            {showAllExecs ? tr("收起") : tr("展开全部 ({0})", executions.length)}
                          </button>
                        )}
                      </div>
                      <div className="flex flex-col gap-1">
                        {(showAllExecs ? executions : executions.slice(0, 8)).map((ex) => (
                          <button
                            key={ex.id}
                            type="button"
                            onClick={() => void loadExecutionDetail(ex.id, detail.id)}
                            className={cn(
                              "flex flex-wrap items-center gap-2 rounded-md border px-2.5 py-1.5 text-left text-[10.5px] transition-colors hover:bg-accent/8",
                              currentExec?.id === ex.id ? "border-accent/40 bg-accent/10" : "border-line"
                            )}
                          >
                            <Pill tone={statusTone(ex.status)}>{statusLabel(ex.status)}</Pill>
                            <span className="font-mono text-[10px] text-tx3">{ex.id}</span>
                            {ex.trigger_kind === "schedule" && (
                              <span className="rounded bg-teal/12 px-1 py-px font-mono text-[9px] text-teal">
                                {tr("定时")}
                              </span>
                            )}
                            {(ex.outputs_count ?? 0) > 0 && (
                              <span className="rounded bg-accent/10 px-1 py-px font-mono text-[9px] text-accent">
                                {tr("{0} 产出", ex.outputs_count ?? 0)}
                              </span>
                            )}
                            {ex.proxy_exit_ip && (
                              <span className="font-mono text-[10px] text-tx3">
                                {ex.proxy_country ? `${ex.proxy_country} ` : ""}
                                {ex.proxy_exit_ip}
                              </span>
                            )}
                            <span className="flex-1" />
                            {ex.duration_ms ? (
                              <span className="font-mono text-[10px] text-tx3">{fmtExecDuration(ex.duration_ms)}</span>
                            ) : null}
                            <span className="font-mono text-[10px] text-tx3">{fmtRelative(ex.started_at)}</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              ) : activeTab === "batch" ? (
                <Suspense fallback={<div className="jh-surface grid place-items-center rounded-[11px] px-4 py-12 text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                  <SourceBatchPanel source={detail} baseParams={paramValues} />
                </Suspense>
              ) : activeTab === "cron" ? (
                <Suspense fallback={<div className="jh-surface grid place-items-center rounded-[11px] px-4 py-12 text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                  <SourceCronEditor
                    source={detail}
                    params={paramValues}
                    onUpdated={() => {
                      void loadList();
                      if (detail?.id) void loadDetail(detail.id);
                    }}
                  />
                </Suspense>
              ) : (
                /* Source Code Preview Tab */
                <div className="flex min-w-0 flex-col gap-2">
                  <div className="mb-2 flex flex-wrap items-center gap-2">
                    <span className="font-mono text-[11px] text-tx3">
                      {detail.filename} · {detail.code_lines ?? 0} {tr("行")} · {((detail.code_bytes ?? 0) / 1024).toFixed(1)} KB
                    </span>
                    <span className="flex-1" />
                    <Button size="sm" onClick={() => void copyCode()}>
                      {copiedCode ? <Check size={12} className="text-teal" /> : <Copy size={12} />}
                      {copiedCode ? tr("已复制") : tr("复制源码")}
                    </Button>
                  </div>
                  <div className="jh-surface max-h-[72vh] min-h-[240px] overflow-auto rounded-[11px] p-1 [&_pre]:m-0 [&_pre]:border-0 [&_pre]:bg-transparent">
                    <Suspense
                      fallback={
                        <pre className="p-2.5 font-mono text-[11.5px] leading-[1.65] text-tx">
                          {detail.code || ""}
                        </pre>
                      }
                    >
                      <CodeBlock code={detail.code || ""} lang={detail.language || "text"} />
                    </Suspense>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </section>

      {/* Create / Edit Source Modal */}
      <Dialog
        open={Boolean(editor)}
        onClose={() => !saving && setEditor(null)}
        title={editor?.id ? tr("编辑源码") : tr("新建源码")}
        description={tr("保存后自动静态解析参数；一键执行默认接入系统代理池与系统邮箱池。")}
        width={860}
        footer={
          <>
            {editor && !editor.id && (
              <Button
                size="sm"
                onClick={() =>
                  setEditor((prev) =>
                    prev
                      ? {
                          ...prev,
                          language: "python",
                          filename: prev.filename || "demo_task.py",
                          code: PYTHON_STARTER_TEMPLATE,
                        }
                      : prev
                  )
                }
              >
                {tr("插入 Python 模板")}
              </Button>
            )}
            <span className="flex-1" />
            <Button size="sm" onClick={() => setEditor(null)} disabled={saving}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => void saveSource()} disabled={saving}>
              {saving ? tr("保存中…") : tr("保存")}
            </Button>
          </>
        }
      >
        {editor && (
          <div className="mt-2 flex flex-col gap-2.5 pr-0.5">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              <label className="flex flex-col gap-1">
                <span className="text-[10.5px] text-tx3">{tr("标题")} *</span>
                <Input
                  value={editor.title}
                  onChange={(e) => setEditor({ ...editor, title: e.target.value })}
                  placeholder={tr("例如：目标站批量注册脚本")}
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[10.5px] text-tx3">{tr("文件名")}</span>
                <Input
                  value={editor.filename}
                  onChange={(e) => setEditor({ ...editor, filename: e.target.value })}
                  placeholder="register_bot.py"
                  className="font-mono"
                />
              </label>
              <div className="flex flex-col gap-1">
                <span className="text-[10.5px] text-tx3">{tr("语言")}</span>
                <Select
                  value={editor.language}
                  onChange={(v) => setEditor({ ...editor, language: v })}
                  ariaLabel={tr("语言")}
                  options={[
                    { value: "python", label: "Python" },
                    { value: "bash", label: "Bash" },
                    { value: "javascript", label: "JavaScript" },
                    { value: "typescript", label: "TypeScript" },
                    { value: "other", label: "Other" },
                  ]}
                />
              </div>
            </div>

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label className="flex flex-col gap-1">
                <span className="text-[10.5px] text-tx3">{tr("关联站点（可选）")}</span>
                <Input
                  value={editor.site}
                  onChange={(e) => setEditor({ ...editor, site: e.target.value })}
                  placeholder="example.com"
                />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[10.5px] text-tx3">{tr("标签（逗号分隔）")}</span>
                <Input
                  value={editor.tags}
                  onChange={(e) => setEditor({ ...editor, tags: e.target.value })}
                  placeholder={tr("例如：注册, 协议, 批量")}
                />
              </label>
            </div>

            <label className="flex flex-col gap-1">
              <span className="text-[10.5px] text-tx3">{tr("说明")}</span>
              <Input
                value={editor.description}
                onChange={(e) => setEditor({ ...editor, description: e.target.value })}
                placeholder={tr("简述脚本用途与关键参数")}
              />
            </label>

            <div className="flex flex-wrap items-center gap-4 rounded-md border border-line bg-bg/60 px-3 py-2 text-[11px]">
              <div className="flex items-center gap-2">
                <Switch
                  on={editor.default_use_proxy}
                  onToggle={() => setEditor({ ...editor, default_use_proxy: !editor.default_use_proxy })}
                  label={tr("默认启用系统代理池")}
                />
                <span className="text-tx2">{tr("默认启用系统代理池")}</span>
              </div>
              <div className="flex items-center gap-2">
                <Switch
                  on={editor.default_use_mail}
                  onToggle={() => setEditor({ ...editor, default_use_mail: !editor.default_use_mail })}
                  label={tr("默认启用系统邮箱池")}
                />
                <span className="text-tx2">{tr("默认启用系统邮箱池")}</span>
              </div>
            </div>

            <label className="flex flex-col gap-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[10.5px] text-tx3">{tr("源代码")} *</span>
                {editorSchema && (
                  <span className="ml-auto flex flex-wrap items-center gap-1">
                    {editorSchema.syntax_error ? (
                      <Pill tone="err">{editorSchema.syntax_error}</Pill>
                    ) : (
                      <Pill tone="ok">{tr("实时识别到 {0} 个参数", editorSchema.params.length)}</Pill>
                    )}
                    {editorSchema.params.slice(0, 6).map((p) => (
                      <span
                        key={p.name}
                        className="rounded border border-line bg-panel2 px-1.5 py-0.5 font-mono text-[9.5px] text-tx2"
                      >
                        {p.cli_flag || p.env_var || p.name}
                        {p.required ? "*" : ""}
                      </span>
                    ))}
                  </span>
                )}
              </div>
              <Textarea
                rows={13}
                value={editor.code}
                onChange={(e) => setEditor({ ...editor, code: e.target.value })}
                placeholder={tr("粘贴或编写完整源代码（推荐使用 argparse 定义运行参数，通过 jinghong_runtime 使用系统代理与邮箱）…")}
                className="font-mono text-[11.5px] leading-[1.55]"
              />
            </label>
          </div>
        )}
      </Dialog>

      {/* Schedule Configuration Modal */}
      <Dialog
        open={scheduleModalOpen}
        onClose={() => !savingSchedule && setScheduleModalOpen(false)}
        title={tr("定时自动执行")}
        description={tr("按固定周期在后台隔离沙盒中运行此脚本，使用脚本默认代理/邮箱策略及当前参数快照。")}
        width={460}
        footer={
          <>
            <Button size="sm" onClick={() => setScheduleModalOpen(false)} disabled={savingSchedule}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => void saveSchedule()} disabled={savingSchedule}>
              {savingSchedule ? tr("保存中…") : tr("保存配置")}
            </Button>
          </>
        }
      >
        <div className="mt-2 flex flex-col gap-3">
          <div className="flex items-center justify-between rounded-md border border-line bg-bg/60 px-3 py-2.5">
            <div>
              <div className="text-[11.5px] font-medium text-tx">{tr("启用后台定时调度")}</div>
              <div className="text-[10px] text-tx3">{tr("失败或超时时将自动触发「源码执行失败」通知推送")}</div>
            </div>
            <Switch
              on={scheduleEnabled}
              onToggle={() => setScheduleEnabled((v) => !v)}
              label={tr("启用后台定时调度")}
            />
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-[10.5px] text-tx3">{tr("执行周期")}</span>
            <Select
              value={String(scheduleIntervalMin)}
              onChange={(v) => setScheduleIntervalMin(Number(v) || 60)}
              ariaLabel={tr("执行周期")}
              options={SCHEDULE_INTERVAL_OPTIONS.map((opt) => ({ value: opt.value, label: opt.label() }))}
            />
          </div>
          {detail?.next_run_at ? (
            <div className="rounded-md border border-line bg-panel2/60 px-2.5 py-1.5 text-[10.5px] text-tx3">
              {tr("下次计划运行：")} <span className="font-mono text-tx2">{fmtRelative(detail.next_run_at)}</span>
            </div>
          ) : null}
        </div>
      </Dialog>

      {/* Revision History & Diff Rollback Modal */}
      <Dialog
        open={revisionsOpen}
        onClose={() => !restoringRevId && setRevisionsOpen(false)}
        title={tr("历史版本与差异回滚")}
        description={tr("每次手动编辑或审批合并 AI 升级提案前，系统都会自动保留历史快照。")}
        width={900}
        footer={
          <>
            <span className="text-[10.5px] text-tx3">
              {activeRevision
                ? tr("对比：历史 v{0} → 当前 v{1}", activeRevision.version, detail?.version ?? 1)
                : ""}
            </span>
            <span className="flex-1" />
            <Button size="sm" onClick={() => setRevisionsOpen(false)} disabled={Boolean(restoringRevId)}>
              {tr("关闭")}
            </Button>
            {activeRevision && (
              <Button
                size="sm"
                variant="primary"
                onClick={() => void restoreRevision()}
                disabled={Boolean(restoringRevId) || revisionDetailLoading}
              >
                <RotateCcw size={12} />
                {restoringRevId ? tr("回滚中…") : tr("回滚到 v{0}", activeRevision.version)}
              </Button>
            )}
          </>
        }
      >
        <div className="mt-2 grid min-h-[340px] grid-cols-1 gap-3 md:grid-cols-[220px_minmax(0,1fr)]">
          <div className="flex max-h-[420px] flex-col gap-1 overflow-auto rounded-md border border-line bg-bg/60 p-1.5">
            {revisionsLoading && <p className="p-2 text-[11px] text-tx3">{tr("正在读取历史版本…")}</p>}
            {!revisionsLoading && revisions.length === 0 && (
              <p className="p-3 text-[11px] text-tx3">{tr("暂无历史版本快照（编辑或升级源码后自动生成）。")}</p>
            )}
            {revisions.map((rev) => {
              const selected = activeRevision?.id === rev.id;
              return (
                <button
                  key={rev.id}
                  type="button"
                  onClick={() => detail && void loadRevisionCode(detail.id, rev.id)}
                  className={cn(
                    "flex flex-col gap-0.5 rounded border px-2 py-1.5 text-left text-[10.5px] transition-colors",
                    selected ? "border-accent/45 bg-accent/12 text-tx" : "border-line bg-panel/60 text-tx2 hover:bg-accent/6"
                  )}
                >
                  <div className="flex items-center justify-between font-mono">
                    <b className="text-accent">v{rev.version}</b>
                    <span className="text-[9.5px] text-tx3">{fmtRelative(rev.created_at)}</span>
                  </div>
                  <span className="truncate text-[10px] text-tx3">{rev.reason || "edit"}</span>
                </button>
              );
            })}
          </div>
          <div className="min-w-0">
            {revisionDetailLoading ? (
              <div className="grid h-full min-h-[260px] place-items-center rounded-md border border-line text-[11px] text-tx3">
                {tr("正在加载版本源码对比…")}
              </div>
            ) : activeRevision && detail ? (
              <TextDiffView
                oldText={activeRevision.code ?? ""}
                newText={detail.code ?? ""}
                oldLabel={`v${activeRevision.version} (${activeRevision.reason})`}
                newLabel={`${tr("当前")} v${detail.version}`}
                maxHeightClass="max-h-[380px]"
              />
            ) : (
              <div className="grid h-full min-h-[260px] place-items-center rounded-md border border-dashed border-line text-[11px] text-tx3">
                {tr("选择左侧历史版本查看行级代码差异")}
              </div>
            )}
          </div>
        </div>
      </Dialog>

      <SourceImportDialog
        open={importOpen}
        defaultSite={siteFilter}
        onClose={() => setImportOpen(false)}
        onImported={(firstId) => {
          if (firstId) pendingSelectRef.current = firstId;
          void loadList().then((nextSel) => {
            if (firstId && nextSel !== firstId && (siteFilter || query.trim())) {
              pendingSelectRef.current = firstId;
              listReqSeq.current += 1;
              setSiteFilter("");
              setQuery("");
            }
          });
        }}
      />

      {confirmNode}
    </div>
  );
}

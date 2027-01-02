import { tr } from "@/i18n";
import { useLocaleKey } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Bookmark,
  BookmarkCheck,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  FileSearch,
  FileText,
  GitCompare,
  Link2,
  Loader2,
  RefreshCw,
  Search,
  Send,
  Unlink,
  X,
} from "lucide-react";
import { ApiError, get, listOf, post, put } from "@/lib/api";
import type {
  DocEntry,
  EvidenceCompareResponse,
  EvidenceContentResponse,
  EvidenceDocumentRef,
  EvidenceItem,
  EvidenceListResponse,
  EvidenceMode,
} from "@/lib/types";
import { cn } from "@/components/ui/cn";
import { Button, Pill, Select } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/Dialog";
import { TextDiffView } from "@/components/TextDiffView";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { getEmptyEvidenceDraft, useDrafts } from "@/stores/drafts";
import { useEvents } from "@/stores/events";
import { events, type ServerMessage } from "@/lib/ws";
import { fmtDay, fmtTime } from "@/lib/format";
import { toolMeta } from "./toolMeta";
import {
  EVIDENCE_CONTENT_LIMIT,
  EVIDENCE_MODES,
  EVIDENCE_PAGE_LIMIT,
  MAX_EVIDENCE_SELECTION,
  buildEvidenceQuery,
  canApplyEvidenceMode,
  evidencePageInfo,
  evidenceSummaryText,
  mergeEvidenceDocuments,
  modeRequiresSelection,
  normalizeEvidenceDocuments,
  normalizeEvidenceItems,
  normalizeEvidenceMemory,
  normalizeEvidenceMode,
  readEvidenceContent,
  readSelectedEvidenceIds,
  toggleEvidenceSelection,
} from "./evidenceModel";

export const EVIDENCE_REFRESH_DEBOUNCE_MS = 1300;
export const EVIDENCE_FALLBACK_POLL_MS = 30_000;

const EVIDENCE_WS_AGENT_KINDS = new Set([
  "tool_end",
  "tool_result",
  "step_end",
  "status_change",
  "run_completed",
  "evidence_updated",
  "task_validation",
  "task_completion",
]);

export function shouldRefreshEvidenceForWsMessage(
  msg: ServerMessage,
  runId: string,
  running: boolean,
): boolean {
  if (!runId) return false;
  if (msg.event === "evidence_updated") {
    const evRunId = String(msg.data?.run_id ?? "");
    return !evRunId || evRunId === runId;
  }
  if (msg.event === "ws:reconnected") {
    return running;
  }
  if (msg.event === "agent_event") {
    const evRunId = String(msg.data?.run_id ?? "");
    if (evRunId !== runId) return false;
    const kind = String(msg.data?.kind ?? "");
    if (!EVIDENCE_WS_AGENT_KINDS.has(kind)) return false;
    return running || kind === "status_change" || kind === "run_completed" || kind === "evidence_updated";
  }
  return false;
}

export function createEvidenceDebouncedRefresh(
  onRefresh: () => void,
  delayMs = EVIDENCE_REFRESH_DEBOUNCE_MS,
  isHidden: () => boolean = () => typeof document !== "undefined" && document.hidden,
) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let pendingWhileHidden = false;
  const cancel = () => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    pendingWhileHidden = false;
  };
  const schedule = () => {
    if (isHidden()) {
      pendingWhileHidden = true;
      return;
    }
    if (timer !== undefined) {
      clearTimeout(timer);
    }
    timer = setTimeout(() => {
      timer = undefined;
      if (isHidden()) {
        pendingWhileHidden = true;
        return;
      }
      pendingWhileHidden = false;
      onRefresh();
    }, delayMs);
  };
  const flushIfVisible = () => {
    if (!pendingWhileHidden || isHidden()) return;
    pendingWhileHidden = false;
    schedule();
  };
  return { schedule, cancel, flushIfVisible };
}

interface DetailState {
  id: string;
  path: string;
  content: string;
  totalChars: number;
  offset: number;
  nextOffset: number | null;
  loading: boolean;
  loadingMore: boolean;
  error: string;
}

interface DocOption {
  id: string;
  title: string;
  site?: string;
}

function fmtStamp(ts: number | null | undefined): string {
  if (!ts) return "—";
  return `${fmtDay(ts)} ${fmtTime(ts)}`;
}

function modeLabel(mode: EvidenceMode): string {
  switch (mode) {
    case "index_first":
      return tr("两阶段");
    case "deep":
      return tr("深度");
    case "manual":
      return tr("手动");
    default:
      return tr("自动");
  }
}

function modeDescription(mode: EvidenceMode): string {
  switch (mode) {
    case "index_first":
      return tr("两阶段：先看索引摘要，再按需读取正文");
    case "deep":
      return tr("深度：读取更完整的证据内容，需选择证据");
    case "manual":
      return tr("手动：仅使用勾选的证据，需选择证据");
    default:
      return tr("自动：由模型按需检索证据");
  }
}

function toolLabel(tool: string | undefined): string {
  const name = (tool || "").trim();
  if (!name) return tr("未知工具");
  const label = toolMeta(name).label;
  return label && label !== name ? `${label} (${name})` : name;
}

function normalizeDocOptions(data: unknown): DocOption[] {
  const docs = listOf<DocEntry>(data, ["documents", "items"]);
  const out: DocOption[] = [];
  for (const doc of docs) {
    const id = String((doc as any)?.id ?? "").trim();
    if (!id) continue;
    out.push({
      id,
      title: String((doc as any)?.title ?? id),
      site: String((doc as any)?.site ?? ""),
    });
  }
  return out;
}

function EvidenceDetailBox({
  detail,
  onLoadPage,
  onReloadPath,
}: {
  detail: DetailState;
  onLoadPage: (offset: number) => void;
  onReloadPath: (path: string) => void;
}) {
  const [pathInput, setPathInput] = useState(detail.path);

  useEffect(() => {
    setPathInput(detail.path);
  }, [detail.id, detail.path]);

  const total = detail.totalChars || detail.content.length;
  return (
    <div className="mt-2 overflow-hidden rounded-md border border-line bg-bg/80">
      <form
        className="flex items-center gap-1.5 border-b border-line/70 px-2 py-1.5"
        onSubmit={(event) => {
          event.preventDefault();
          onReloadPath(pathInput.trim());
        }}
      >
        <input
          value={pathInput}
          onChange={(event) => setPathInput(event.target.value)}
          placeholder={tr("路径（可选），例如 network.entries.3")}
          aria-label={tr("证据读取路径")}
          className="h-6 min-w-0 flex-1 rounded border border-line bg-panel px-1.5 font-mono text-[9.5px] text-tx outline-none placeholder:text-tx3 focus:border-accent/60"
        />
        <button
          type="submit"
          disabled={detail.loading || detail.loadingMore}
          className="inline-flex h-6 shrink-0 items-center rounded border border-line-strong bg-panel px-1.5 text-[9.5px] text-tx2 hover:border-accent/40 hover:text-tx disabled:opacity-45"
        >
          {tr("读取")}
        </button>
      </form>
      {detail.loading ? (
        <div className="flex items-center justify-center gap-1.5 px-2 py-4 text-[10px] text-tx3">
          <Loader2 size={12} className="animate-spin text-accent" />
          {tr("加载中…")}
        </div>
      ) : detail.error && !detail.content ? (
        <div className="flex items-start gap-1.5 px-2 py-2 text-[10px] leading-relaxed text-danger">
          <AlertTriangle size={12} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span className="min-w-0 flex-1 break-words">{detail.error}</span>
        </div>
      ) : (
        <>
          <pre className="max-h-[240px] overflow-auto whitespace-pre-wrap break-all p-2 font-mono text-[10px] leading-relaxed text-tx2">
            {detail.content || tr("（无内容）")}
          </pre>
          {detail.error && (
            <div className="flex items-start gap-1.5 border-t border-danger/25 bg-danger/8 px-2 py-1.5 text-[9.5px] leading-relaxed text-danger">
              <AlertTriangle size={11} className="mt-0.5 shrink-0" aria-hidden="true" />
              <span className="min-w-0 flex-1 break-words">{detail.error}</span>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-1.5 border-t border-line/70 px-2 py-1.5 text-[9.5px] text-tx3">
            <span className="font-mono">{tr("已加载 {0}/{1} 字符", detail.content.length, total)}</span>
            {detail.nextOffset != null && (
              <button
                type="button"
                disabled={detail.loadingMore}
                onClick={() => onLoadPage(detail.nextOffset!)}
                className="ml-auto inline-flex h-6 items-center gap-1 rounded border border-accent/35 bg-accent/10 px-1.5 text-[9.5px] font-medium text-accent hover:bg-accent/18 disabled:opacity-45"
              >
                {detail.loadingMore && <Loader2 size={10} className="animate-spin" />}
                {tr("加载更多")}
              </button>
            )}
          </div>
        </>
      )}
    </div>
  );
}

export function EvidencePanel({ runId }: { runId: string }) {
  const locale = useLocaleKey();
  const runStatus = useEvents((state) => state.byRun[runId]?.status);
  const focusedEvidence = useUi((state) => state.focusedEvidence);
  const clearFocusedEvidence = useUi((state) => state.clearFocusedEvidence);
  const quoteEvidence = useUi((state) => state.quoteEvidence);
  const running = runStatus === "running" || runStatus === "waiting_for_human";

  const [items, setItems] = useState<EvidenceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [memory, setMemory] = useState<{ read_ids: string[]; recent_refs: string[] }>({
    read_ids: [],
    recent_refs: [],
  });
  const [mode, setMode] = useState<EvidenceMode>("auto");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);
  const initialDraft = useDrafts.getState().evidenceByRun[runId] ?? getEmptyEvidenceDraft();
  const [queryInput, setQueryInput] = useState(() => initialDraft.query);
  const [query, setQuery] = useState(() => initialDraft.query.trim());
  const [kind, setKind] = useState(() => initialDraft.kind);
  const [knownKinds, setKnownKinds] = useState<string[]>([]);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [refreshTick, setRefreshTick] = useState(0);
  const [savingMode, setSavingMode] = useState(false);

  const [expandedId, setExpandedId] = useState("");
  const [focusId, setFocusId] = useState("");
  const [detail, setDetail] = useState<DetailState | null>(null);

  const [retainBusy, setRetainBusy] = useState("");
  const [compareLeft, setCompareLeft] = useState(() => initialDraft.compareA);
  const [compareRight, setCompareRight] = useState(() => initialDraft.compareB);
  const [compareOpen, setCompareOpen] = useState(false);
  const [compareLoading, setCompareLoading] = useState(false);
  const [compareError, setCompareError] = useState("");
  const [compareData, setCompareData] = useState<EvidenceCompareResponse | null>(null);
  const [comparePathInput, setComparePathInput] = useState("");

  const [linkEvidenceId, setLinkEvidenceId] = useState("");
  const [docQuery, setDocQuery] = useState("");
  const [docOptions, setDocOptions] = useState<DocOption[]>([]);
  const [docsLoading, setDocsLoading] = useState(false);
  const [docError, setDocError] = useState("");
  const [linkBusyDocId, setLinkBusyDocId] = useState("");

  const listSeq = useRef(0);
  const detailSeq = useRef(0);
  const compareSeq = useRef(0);
  const docSeq = useRef(0);
  const handledFocusSeq = useRef(0);
  const runIdRef = useRef(runId);
  const wasRunningRef = useRef(running);
  const previousRunIdRef = useRef(runId);
  const scrolledFocusRef = useRef("");
  runIdRef.current = runId;

  const markDirty = useCallback(() => {
    dirtyRef.current = true;
    setDirty(true);
  }, []);

  useEffect(() => {
    listSeq.current += 1;
    detailSeq.current += 1;
    compareSeq.current += 1;
    docSeq.current += 1;
    setItems([]);
    setTotal(0);
    setMemory({ read_ids: [], recent_refs: [] });
    setMode("auto");
    setSelectedIds([]);
    dirtyRef.current = false;
    setDirty(false);
    const restored = useDrafts.getState().evidenceByRun[runId] ?? getEmptyEvidenceDraft();
    setQueryInput(restored.query);
    setQuery(restored.query.trim());
    setKind(restored.kind);
    setKnownKinds([]);
    setOffset(0);
    setLoading(false);
    setError("");
    setExpandedId("");
    setFocusId("");
    setDetail(null);
    setRetainBusy("");
    setCompareLeft(restored.compareA);
    setCompareRight(restored.compareB);
    setCompareOpen(false);
    setCompareLoading(false);
    setCompareError("");
    setCompareData(null);
    setComparePathInput("");
    setLinkEvidenceId("");
    setDocQuery("");
    setDocOptions([]);
    setDocError("");
    setLinkBusyDocId("");
    scrolledFocusRef.current = "";
  }, [runId]);

  useEffect(() => {
    const wasRunning = wasRunningRef.current;
    const previousRunId = previousRunIdRef.current;
    wasRunningRef.current = running;
    previousRunIdRef.current = runId;
    if (previousRunId === runId && wasRunning && !running) {
      setRefreshTick((tick) => tick + 1);
    }
  }, [running, runId]);

  useEffect(() => {
    if (!runId) return;
    const debouncer = createEvidenceDebouncedRefresh(
      () => setRefreshTick((tick) => tick + 1),
      EVIDENCE_REFRESH_DEBOUNCE_MS,
    );
    const onEvidence = (e: Event) => {
      const detail = (e as CustomEvent<{ run_id?: string }>).detail;
      if (detail?.run_id && detail.run_id !== runId) return;
      debouncer.schedule();
    };
    const onVisibility = () => debouncer.flushIfVisible();
    const unsubWs = events.subscribe((msg) => {
      if (shouldRefreshEvidenceForWsMessage(msg, runId, running)) {
        debouncer.schedule();
      }
    });
    window.addEventListener("jh:evidence-updated", onEvidence);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      unsubWs();
      window.removeEventListener("jh:evidence-updated", onEvidence);
      document.removeEventListener("visibilitychange", onVisibility);
      debouncer.cancel();
    };
  }, [runId, running]);

  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      setRefreshTick((tick) => tick + 1);
    }, EVIDENCE_FALLBACK_POLL_MS);
    return () => window.clearInterval(timer);
  }, [running, runId]);

  useEffect(() => {
    if (!runId) return;
    useDrafts.getState().patchEvidenceDraft(runId, {
      query: queryInput,
      kind,
      compareA: compareLeft,
      compareB: compareRight,
    });
  }, [runId, queryInput, kind, compareLeft, compareRight]);

  useEffect(() => {
    const timer = window.setTimeout(() => setQuery(queryInput.trim()), queryInput.trim() ? 220 : 0);
    return () => window.clearTimeout(timer);
  }, [queryInput]);

  useEffect(() => {
    setOffset(0);
  }, [query, kind]);

  useEffect(() => {
    if (!runId) {
      setItems([]);
      setTotal(0);
      return;
    }
    const controller = new AbortController();
    const seq = ++listSeq.current;
    setLoading(true);
    setError("");
    const qs = buildEvidenceQuery({ query, kind, limit: EVIDENCE_PAGE_LIMIT, offset });
    get<EvidenceListResponse>(
      `/api/agent/runs/${encodeURIComponent(runId)}/evidence?${qs}`,
      controller.signal,
    )
      .then((data) => {
        if (seq !== listSeq.current) return;
        const nextItems = normalizeEvidenceItems(data?.items);
        setItems(nextItems);
        const rawTotal = Number(data?.total);
        setTotal(Number.isFinite(rawTotal) && rawTotal >= 0 ? rawTotal : nextItems.length);
        setMemory(normalizeEvidenceMemory(data?.memory));
        if (!dirtyRef.current) {
          setMode(normalizeEvidenceMode(data?.mode));
          setSelectedIds(readSelectedEvidenceIds(data ?? {}));
        }
        setKnownKinds((prev) => {
          const next = new Set(prev);
          for (const item of nextItems) {
            const value = String(item.kind ?? "").trim();
            if (value) next.add(value);
          }
          if (kind) next.add(kind);
          return Array.from(next).sort();
        });
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== listSeq.current) return;
        setError(err instanceof ApiError ? err.detail : tr("证据列表读取失败"));
      })
      .finally(() => {
        if (seq === listSeq.current) setLoading(false);
      });
    return () => controller.abort();
  }, [runId, query, kind, offset, refreshTick]);

  const loadDetail = useCallback(
    async (id: string, path: string, pageOffset: number, reset: boolean) => {
      if (!runId || !id) return;
      const seq = ++detailSeq.current;
      setExpandedId(id);
      setDetail((prev) => {
        if (!reset && prev && prev.id === id) {
          return { ...prev, loadingMore: true, error: "" };
        }
        return {
          id,
          path,
          content: "",
          totalChars: 0,
          offset: pageOffset,
          nextOffset: null,
          loading: true,
          loadingMore: false,
          error: "",
        };
      });
      try {
        const params = new URLSearchParams();
        if (path.trim()) params.set("path", path.trim());
        params.set("offset", String(Math.max(0, pageOffset)));
        params.set("limit", String(EVIDENCE_CONTENT_LIMIT));
        const data = await get<EvidenceContentResponse>(
          `/api/agent/runs/${encodeURIComponent(runId)}/evidence/${encodeURIComponent(id)}?${params.toString()}`,
        );
        if (seq !== detailSeq.current) return;
        const page = readEvidenceContent(data);
        setDetail((prev) => {
          if (!prev || prev.id !== id || reset || pageOffset === 0) {
            return {
              id,
              path,
              ...page,
              loading: false,
              loadingMore: false,
              error: "",
            };
          }
          return {
            ...prev,
            path,
            content: prev.content + page.content,
            totalChars: page.totalChars,
            offset: page.offset,
            nextOffset: page.nextOffset,
            loading: false,
            loadingMore: false,
            error: "",
          };
        });
      } catch (err) {
        if (seq !== detailSeq.current) return;
        const message = err instanceof ApiError ? err.detail : tr("证据详情读取失败");
        setDetail((prev) => {
          if (!prev || prev.id !== id) {
            return {
              id,
              path,
              content: "",
              totalChars: 0,
              offset: pageOffset,
              nextOffset: null,
              loading: false,
              loadingMore: false,
              error: message,
            };
          }
          return { ...prev, loading: false, loadingMore: false, error: message };
        });
      }
    },
    [runId],
  );

  useEffect(() => {
    if (!focusedEvidence || focusedEvidence.runId !== runId) return;
    if (handledFocusSeq.current === focusedEvidence.seq) return;
    handledFocusSeq.current = focusedEvidence.seq;
    clearFocusedEvidence();
    setQueryInput(focusedEvidence.evidenceId);
    setQuery(focusedEvidence.evidenceId);
    setKind("");
    setOffset(0);
    setFocusId(focusedEvidence.evidenceId);
    scrolledFocusRef.current = "";
    void loadDetail(focusedEvidence.evidenceId, "", 0, true);
  }, [focusedEvidence, runId, clearFocusedEvidence, loadDetail]);

  useEffect(() => {
    if (!focusId) {
      scrolledFocusRef.current = "";
      return;
    }
    if (!items.some((item) => item.evidence_id === focusId)) return;
    const focusKey = `${runId}:${focusId}`;
    if (scrolledFocusRef.current === focusKey) return;
    scrolledFocusRef.current = focusKey;
    const target = document.getElementById(`evidence-${runId}-${focusId}`);
    target?.scrollIntoView({ block: "nearest" });
  }, [items, focusId, loading, runId]);

  useEffect(() => {
    if (!linkEvidenceId) return;
    const controller = new AbortController();
    const seq = ++docSeq.current;
    setDocError("");
    setDocsLoading(true);
    const timer = window.setTimeout(
      () => {
        const q = docQuery.trim();
        const path = `/api/documents${q ? `?q=${encodeURIComponent(q)}` : ""}`;
        get<unknown>(path, controller.signal)
          .then((data) => {
            if (seq !== docSeq.current) return;
            setDocOptions(normalizeDocOptions(data));
          })
          .catch((err) => {
            if (controller.signal.aborted || seq !== docSeq.current) return;
            setDocError(err instanceof ApiError ? err.detail : tr("文档列表读取失败"));
            setDocOptions([]);
          })
          .finally(() => {
            if (seq === docSeq.current) setDocsLoading(false);
          });
      },
      docQuery.trim() ? 220 : 0,
    );
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [linkEvidenceId, docQuery]);

  const pageInfo = useMemo(() => evidencePageInfo(total, offset, EVIDENCE_PAGE_LIMIT), [total, offset]);
  const kindOptions = useMemo(() => {
    const all = new Set(knownKinds);
    if (kind) all.add(kind);
    return [
      { value: "", label: tr("全部类型") },
      ...Array.from(all)
        .sort()
        .map((value) => ({ value, label: value })),
    ];
  }, [knownKinds, kind, locale]);

  const readSet = useMemo(() => new Set(memory.read_ids), [memory.read_ids]);
  const recentSet = useMemo(() => new Set(memory.recent_refs), [memory.recent_refs]);
  const focusItemInList = Boolean(focusId && items.some((item) => item.evidence_id === focusId));
  const linkItem = linkEvidenceId
    ? items.find((item) => item.evidence_id === linkEvidenceId) ?? null
    : null;

  const toggleSelect = (id: string) => {
    const result = toggleEvidenceSelection(selectedIds, id, MAX_EVIDENCE_SELECTION);
    if (!result.changed) {
      if (result.reason === "limit") {
        toast(tr("最多选择 {0} 条证据", MAX_EVIDENCE_SELECTION), true);
      }
      return;
    }
    setSelectedIds(result.ids);
    markDirty();
  };

  const changeMode = (next: EvidenceMode) => {
    if (next === mode) return;
    setMode(next);
    markDirty();
  };

  const saveMode = async () => {
    if (!runId || savingMode) return;
    if (!canApplyEvidenceMode(mode, selectedIds.length)) {
      toast(tr("手动 / 深度模式需至少选择 1 条证据"), true);
      return;
    }
    const targetRunId = runId;
    setSavingMode(true);
    try {
      const data = await put<{
        mode?: string;
        selected_ids?: string[];
        evidence_ids?: string[];
      }>(`/api/agent/runs/${encodeURIComponent(targetRunId)}/evidence/mode`, {
        mode,
        evidence_ids: selectedIds,
      });
      if (runIdRef.current !== targetRunId) return;
      const serverSelected = readSelectedEvidenceIds(data ?? {});
      const nextSelected = serverSelected.length ? serverSelected : selectedIds;
      setSelectedIds(nextSelected);
      if (data?.mode) setMode(normalizeEvidenceMode(data.mode));
      dirtyRef.current = false;
      setDirty(false);
      if (modeRequiresSelection(mode)) {
        toast(tr("已应用 {0} 条证据用于下一轮分析", nextSelected.length));
      } else {
        toast(tr("已保存证据分析设置"));
      }
      setRefreshTick((tick) => tick + 1);
    } catch (err) {
      if (runIdRef.current !== targetRunId) return;
      toast(err instanceof ApiError ? err.detail : tr("证据模式保存失败"), true);
    } finally {
      if (runIdRef.current === targetRunId) setSavingMode(false);
    }
  };

  const toggleDetail = (id: string) => {
    if (expandedId === id && detail?.id === id) {
      detailSeq.current += 1;
      setExpandedId("");
      setDetail(null);
      return;
    }
    setFocusId("");
    void loadDetail(id, "", 0, true);
  };

  const toggleRetain = async (item: EvidenceItem) => {
    if (!runId || retainBusy) return;
    const targetRunId = runId;
    const next = !item.retained;
    setRetainBusy(item.evidence_id);
    try {
      const data = await post<{ retained?: boolean; expires_at?: number | null }>(
        `/api/agent/runs/${encodeURIComponent(targetRunId)}/evidence/${encodeURIComponent(item.evidence_id)}/retain`,
        { retained: next },
      );
      if (runIdRef.current !== targetRunId) return;
      setItems((prev) =>
        prev.map((entry) =>
          entry.evidence_id === item.evidence_id
            ? {
                ...entry,
                retained: typeof data?.retained === "boolean" ? data.retained : next,
                expires_at: data && "expires_at" in data ? data.expires_at ?? null : entry.expires_at,
              }
            : entry,
        ),
      );
      toast(next ? tr("已保留证据") : tr("已取消保留"));
    } catch (err) {
      if (runIdRef.current !== targetRunId) return;
      toast(err instanceof ApiError ? err.detail : tr("保留操作失败"), true);
    } finally {
      if (runIdRef.current === targetRunId) setRetainBusy("");
    }
  };

  const quote = (id: string) => {
    quoteEvidence(runId, id);
  };

  const pickCompare = (side: "left" | "right", id: string) => {
    if (side === "left") {
      setCompareLeft(id);
      if (compareRight === id) setCompareRight("");
    } else {
      setCompareRight(id);
      if (compareLeft === id) setCompareLeft("");
    }
  };

  const runCompare = async (path: string) => {
    if (!runId || !compareLeft || !compareRight || compareLeft === compareRight) return;
    const seq = ++compareSeq.current;
    setCompareOpen(true);
    setCompareLoading(true);
    setCompareError("");
    setCompareData(null);
    try {
      const body: { left_id: string; right_id: string; path?: string } = {
        left_id: compareLeft,
        right_id: compareRight,
      };
      const cleanPath = path.trim();
      if (cleanPath) body.path = cleanPath;
      const data = await post<EvidenceCompareResponse>(
        `/api/agent/runs/${encodeURIComponent(runId)}/evidence/compare`,
        body,
      );
      if (seq !== compareSeq.current) return;
      setCompareData({
        left: String(data?.left ?? ""),
        right: String(data?.right ?? ""),
        truncated: Boolean(data?.truncated),
      });
    } catch (err) {
      if (seq !== compareSeq.current) return;
      setCompareError(err instanceof ApiError ? err.detail : tr("证据对比失败"));
    } finally {
      if (seq === compareSeq.current) setCompareLoading(false);
    }
  };

  const setDocumentLink = async (
    item: EvidenceItem,
    doc: EvidenceDocumentRef,
    linked: boolean,
  ) => {
    if (!runId || linkBusyDocId) return;
    const targetRunId = runId;
    setLinkBusyDocId(doc.id);
    try {
      await post(
        `/api/agent/runs/${encodeURIComponent(targetRunId)}/evidence/${encodeURIComponent(item.evidence_id)}/documents`,
        { doc_id: doc.id, linked },
      );
      if (runIdRef.current !== targetRunId) return;
      setItems((prev) =>
        prev.map((entry) =>
          entry.evidence_id === item.evidence_id
            ? { ...entry, documents: mergeEvidenceDocuments(entry.documents, doc, linked) }
            : entry,
        ),
      );
      toast(linked ? tr("已关联到文档") : tr("已取消关联文档"));
    } catch (err) {
      if (runIdRef.current !== targetRunId) return;
      toast(err instanceof ApiError ? err.detail : tr("文档关联失败"), true);
    } finally {
      if (runIdRef.current === targetRunId) setLinkBusyDocId("");
    }
  };

  const compareLabel = (id: string) => {
    const item = items.find((entry) => entry.evidence_id === id);
    return item ? `${id} · ${toolLabel(item.tool)}` : id;
  };

  if (!runId) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-6 text-center text-[10.5px] leading-relaxed text-tx3">
        {tr("发起任务后，这里会列出可检索证据。")}
      </div>
    );
  }

  const applyDisabled = savingMode || !canApplyEvidenceMode(mode, selectedIds.length);

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col" data-evidence-panel data-evidence-run={runId}>
      <section aria-label={tr("证据检索")} className="shrink-0 space-y-1.5 border-b border-line bg-panel px-2.5 py-2">
        <div className="flex items-center gap-1.5">
          <label className="flex min-h-[28px] max-sm:h-9 min-w-0 flex-1 items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
            <Search size={12} strokeWidth={1.7} className="shrink-0" aria-hidden="true" />
            <input
              value={queryInput}
              onChange={(event) => setQueryInput(event.target.value)}
              placeholder={tr("检索证据 ID / 工具 / 摘要")}
              aria-label={tr("检索证据")}
              className="min-w-0 flex-1 bg-transparent text-[11px] text-tx outline-none placeholder:text-tx3"
            />
            {queryInput && (
              <button
                type="button"
                aria-label={tr("清除检索词")}
                onClick={() => setQueryInput("")}
                className="grid h-5 w-5 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
              >
                <X size={11} strokeWidth={1.8} />
              </button>
            )}
          </label>
          <button
            type="button"
            aria-label={tr("刷新证据")}
            title={tr("刷新证据")}
            onClick={() => setRefreshTick((tick) => tick + 1)}
            className="grid h-[28px] w-[28px] shrink-0 place-items-center rounded-md border border-line bg-panel2 text-tx3 hover:border-accent/35 hover:text-tx"
          >
            <RefreshCw size={12} className={loading ? "animate-spin" : ""} strokeWidth={1.7} />
          </button>
        </div>

        <div className="flex items-center gap-1.5">
          <Select
            size="sm"
            value={kind}
            onChange={setKind}
            options={kindOptions}
            ariaLabel={tr("证据类型筛选")}
            className="min-w-0 flex-1"
          />
          <span className="shrink-0 rounded border border-line bg-bg/60 px-1.5 py-0.5 font-mono text-[9px] text-tx3">
            {tr("共 {0} 条", total)}
          </span>
        </div>

        <div>
          <div className="flex items-center justify-between gap-1 text-[9.5px] text-tx3">
            <span className="font-medium text-tx2">{tr("证据检索模式")}</span>
            <span>{tr("已选 {0}/{1}", selectedIds.length, MAX_EVIDENCE_SELECTION)}</span>
          </div>
          <div role="group" aria-label={tr("证据检索模式")} className="mt-1 grid grid-cols-4 gap-1">
            {EVIDENCE_MODES.map((value) => (
              <button
                key={value}
                type="button"
                aria-pressed={mode === value}
                title={modeDescription(value)}
                onClick={() => changeMode(value)}
                className={cn(
                  "inline-flex h-6 items-center justify-center rounded border px-1 text-[9.5px] font-medium transition-colors",
                  mode === value
                    ? "border-accent/55 bg-accent/15 text-accent"
                    : "border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx",
                )}
              >
                {modeLabel(value)}
              </button>
            ))}
          </div>
          <p className="mt-1 text-[9.5px] leading-snug text-tx3">{modeDescription(mode)}</p>
        </div>

        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[9px] text-tx3">
          <span>{tr("跨轮记忆：已读 {0} · 近期引用 {1}", memory.read_ids.length, memory.recent_refs.length)}</span>
          {dirty && <span className="text-amber">{tr("未保存")}</span>}
        </div>
        <div className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 text-[9px] leading-snug text-tx3">
            {modeRequiresSelection(mode) && selectedIds.length === 0
              ? tr("手动 / 深度模式需至少选择 1 条证据")
              : tr("仅插入引用标记，不自动发送、不插入正文")}
          </span>
          <button
            type="button"
            disabled={applyDisabled}
            onClick={() => void saveMode()}
            className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-accent/45 bg-accent/12 px-2 text-[9.5px] font-medium text-accent hover:bg-accent/20 disabled:opacity-45"
          >
            {savingMode && <Loader2 size={10} className="animate-spin" />}
            {savingMode ? tr("保存中…") : modeRequiresSelection(mode) ? tr("分析所选证据") : tr("应用模式")}
          </button>
        </div>
      </section>

      <div className="min-h-0 flex-1 overflow-auto overscroll-contain p-2 pb-3">
        {(compareLeft || compareRight) && (
          <section aria-label={tr("证据对比")} className="mb-2 rounded-md border border-accent/30 bg-accent/5 p-2 text-[9.5px]">
            <div className="flex items-center gap-1.5">
              <GitCompare size={12} className="shrink-0 text-accent" aria-hidden="true" />
              <span className="font-medium text-tx2">{tr("对比草稿")}</span>
              <span className="ml-auto font-mono text-tx3">A → B</span>
            </div>
            <div className="mt-1 space-y-1">
              <div className="flex items-center gap-1.5">
                <span className="w-3 shrink-0 font-mono text-tx3">A</span>
                <span className="min-w-0 flex-1 truncate font-mono text-tx2">{compareLeft || tr("未选择")}</span>
                {compareLeft && (
                  <button type="button" aria-label={tr("清除对比 A")} onClick={() => setCompareLeft("")} className="text-tx3 hover:text-tx">
                    <X size={10} />
                  </button>
                )}
              </div>
              <div className="flex items-center gap-1.5">
                <span className="w-3 shrink-0 font-mono text-tx3">B</span>
                <span className="min-w-0 flex-1 truncate font-mono text-tx2">{compareRight || tr("未选择")}</span>
                {compareRight && (
                  <button type="button" aria-label={tr("清除对比 B")} onClick={() => setCompareRight("")} className="text-tx3 hover:text-tx">
                    <X size={10} />
                  </button>
                )}
              </div>
            </div>
            <div className="mt-1.5 flex items-center gap-1.5">
              <span className="min-w-0 flex-1 text-[9px] text-tx3">
                {compareLeft && compareRight && compareLeft === compareRight
                  ? tr("请选择两条不同的证据进行对比")
                  : !compareLeft || !compareRight
                    ? tr("请在证据卡片上选择 A / B")
                    : tr("比较同一证据路径下的内容差异")}
              </span>
              <button
                type="button"
                disabled={!compareLeft || !compareRight || compareLeft === compareRight || compareLoading}
                onClick={() => void runCompare(comparePathInput)}
                className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-accent/45 bg-accent/12 px-2 text-[9.5px] font-medium text-accent hover:bg-accent/20 disabled:opacity-45"
              >
                {compareLoading && <Loader2 size={10} className="animate-spin" />}
                {tr("开始对比")}
              </button>
            </div>
          </section>
        )}

        {error && (
          <div className="mb-2 flex items-start gap-1.5 rounded-md border border-danger/35 bg-danger/10 px-2 py-1.5 text-[10px] leading-relaxed text-danger">
            <AlertTriangle size={12} className="mt-0.5 shrink-0" aria-hidden="true" />
            <span className="min-w-0 flex-1 break-words">{error}</span>
            <button type="button" onClick={() => setRefreshTick((tick) => tick + 1)} className="shrink-0 underline">
              {tr("重试")}
            </button>
          </div>
        )}

        {loading && items.length === 0 && (
          <div className="flex items-center justify-center gap-1.5 py-6 text-[10px] text-tx3">
            <Loader2 size={12} className="animate-spin text-accent" />
            {tr("加载中…")}
          </div>
        )}

        {focusId && !loading && !focusItemInList && (
          <article className="mb-2 rounded-lg border border-accent/40 bg-accent/5 p-2">
            <div className="flex items-center gap-1.5">
              <FileSearch size={12} className="shrink-0 text-accent" aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate font-mono text-[10px] text-tx">{focusId}</span>
              <button
                type="button"
                onClick={() => quote(focusId)}
                className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-line-strong bg-panel px-1.5 text-[9.5px] text-tx2 hover:border-accent/40 hover:text-tx"
              >
                <Send size={9} strokeWidth={1.8} />
                {tr("引用")}
              </button>
              <button
                type="button"
                aria-label={tr("关闭定位证据")}
                onClick={() => {
                  detailSeq.current += 1;
                  setFocusId("");
                  setExpandedId("");
                  setDetail(null);
                }}
                className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
              >
                <X size={11} />
              </button>
            </div>
            {detail && detail.id === focusId ? (
              <EvidenceDetailBox
                detail={detail}
                onLoadPage={(next) => void loadDetail(focusId, detail.path, next, false)}
                onReloadPath={(path) => void loadDetail(focusId, path, 0, true)}
              />
            ) : (
              <p className="mt-1 text-[9.5px] text-tx3">{tr("该证据不在当前检索页，已按 ID 直接读取详情。")}</p>
            )}
          </article>
        )}

        {!loading && !error && items.length === 0 && (
          <p className="px-1.5 py-6 text-center text-[10.5px] leading-relaxed text-tx3">
            {query || kind
              ? tr("未找到匹配的证据")
              : tr("还没有证据记录。发起任务后，较大工具结果会自动沉淀为可检索证据。")}
          </p>
        )}

        {items.map((item) => {
          const id = item.evidence_id;
          const isOpen = expandedId === id;
          const isRead = readSet.has(id);
          const isRecent =
            recentSet.has(id) ||
            memory.recent_refs.some((ref) => ref.includes(id) || ref.includes(`[证据:${id}]`));
          const selected = selectedIds.includes(id);
          const docs = normalizeEvidenceDocuments(item.documents);
          const summaryText = evidenceSummaryText(item.summary);
          const stamp = fmtStamp(item.created_at);
          const expiry = item.expires_at ? fmtStamp(item.expires_at) : "";
          const charCount = Number.isFinite(Number(item.chars)) ? Number(item.chars) : 0;
          const comparingLeft = compareLeft === id;
          const comparingRight = compareRight === id;
          return (
            <article
              key={id}
              id={`evidence-${runId}-${id}`}
              data-evidence-id={id}
              data-evidence-retained={item.retained ? "true" : "false"}
              className={cn(
                "mb-2 rounded-lg border bg-panel2/40 p-2 transition-colors",
                isOpen ? "border-accent/45 bg-accent/5" : "border-line hover:border-accent/25",
              )}
            >
              <div className="flex items-start gap-2">
                <input
                  type="checkbox"
                  checked={selected}
                  onChange={() => toggleSelect(id)}
                  aria-label={`${tr("选择证据")} ${id}`}
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-[var(--accent)]"
                />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="min-w-0 truncate font-mono text-[10px] font-medium text-tx" title={id}>
                      {id}
                    </span>
                    {item.retained && <Pill tone="ok" className="h-[18px] px-1.5 text-[8.5px]">{tr("已保留")}</Pill>}
                    {isRead && <Pill tone="idle" className="h-[18px] px-1.5 text-[8.5px]">{tr("已读")}</Pill>}
                    {isRecent && <Pill tone="accent" className="h-[18px] px-1.5 text-[8.5px]">{tr("近期引用")}</Pill>}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[9.5px] text-tx3">
                    <span className="max-w-full truncate" title={item.tool || ""}>{toolLabel(item.tool)}</span>
                    {item.kind && <span className="rounded bg-panel2 px-1 py-px font-mono text-[8.5px] text-tx2">{item.kind}</span>}
                    <span>{tr("{0} 字符", charCount)}</span>
                    <span className="font-mono">{stamp}</span>
                  </div>
                  {summaryText && (
                    <p
                      className="mt-1 line-clamp-3 break-words font-mono text-[9.5px] leading-relaxed text-tx2"
                      title={summaryText}
                    >
                      {summaryText}
                    </p>
                  )}
                  {(docs.length > 0 || item.retained || expiry) && (
                    <div className="mt-1 flex flex-wrap items-center gap-1">
                      {docs.map((doc) => (
                        <span
                          key={doc.id}
                          className="inline-flex max-w-full items-center gap-0.5 rounded border border-line bg-panel px-1.5 py-0.5 text-[9px] text-tx2"
                        >
                          <button
                            type="button"
                            onClick={() => useUi.getState().openDocument(doc.id)}
                            title={tr("打开文档")}
                            className="inline-flex min-w-0 items-center gap-0.5 text-accent hover:underline"
                          >
                            <FileText size={9} strokeWidth={1.8} className="shrink-0" />
                            <span className="max-w-[120px] truncate">{doc.title || doc.id}</span>
                          </button>
                          <button
                            type="button"
                            aria-label={`${tr("取消关联文档")} ${doc.title || doc.id}`}
                            title={tr("取消关联文档")}
                            disabled={linkBusyDocId === doc.id}
                            onClick={() => void setDocumentLink(item, { id: doc.id, title: doc.title || doc.id }, false)}
                            className="grid h-4 w-4 shrink-0 place-items-center rounded text-tx3 hover:bg-danger/12 hover:text-danger disabled:opacity-45"
                          >
                            <X size={9} />
                          </button>
                        </span>
                      ))}
                      {item.retained ? (
                        <span className="text-[8.5px] text-teal">{tr("保留中 · 不自动过期")}</span>
                      ) : expiry ? (
                        <span className="text-[8.5px] text-tx3">{tr("到期 {0}", expiry)}</span>
                      ) : null}
                    </div>
                  )}
                  <div className="mt-1.5 flex flex-wrap items-center gap-1">
                    <button
                      type="button"
                      aria-expanded={isOpen}
                      onClick={() => toggleDetail(id)}
                      className="inline-flex h-6 items-center gap-0.5 rounded border border-line bg-panel px-1.5 text-[9px] text-tx2 hover:border-accent/35 hover:text-tx"
                    >
                      {isOpen ? <ChevronUp size={10} /> : <ChevronDown size={10} />}
                      {isOpen ? tr("收起详情") : tr("详情")}
                    </button>
                    <button
                      type="button"
                      onClick={() => quote(id)}
                      title={tr("仅插入引用标记，不自动发送、不插入正文")}
                      className="inline-flex h-6 items-center gap-0.5 rounded border border-accent/30 bg-accent/8 px-1.5 text-[9px] text-accent hover:bg-accent/16"
                    >
                      <Send size={9} strokeWidth={1.8} />
                      {tr("引用")}
                    </button>
                    <button
                      type="button"
                      disabled={retainBusy === id}
                      onClick={() => void toggleRetain(item)}
                      className={cn(
                        "inline-flex h-6 items-center gap-0.5 rounded border px-1.5 text-[9px] disabled:opacity-45",
                        item.retained
                          ? "border-teal/35 bg-teal/10 text-teal hover:bg-teal/16"
                          : "border-line bg-panel text-tx2 hover:border-accent/35 hover:text-tx",
                      )}
                    >
                      {retainBusy === id ? (
                        <Loader2 size={9} className="animate-spin" />
                      ) : item.retained ? (
                        <BookmarkCheck size={9} strokeWidth={1.8} />
                      ) : (
                        <Bookmark size={9} strokeWidth={1.8} />
                      )}
                      {item.retained ? tr("取消保留") : tr("保留")}
                    </button>
                    <button
                      type="button"
                      aria-pressed={comparingLeft}
                      title={tr("设为对比左侧 A")}
                      onClick={() => pickCompare("left", id)}
                      className={cn(
                        "inline-flex h-6 items-center rounded border px-1.5 text-[9px]",
                        comparingLeft
                          ? "border-accent/55 bg-accent/15 text-accent"
                          : "border-line bg-panel text-tx3 hover:border-accent/35 hover:text-tx",
                      )}
                    >
                      {tr("对比 A")}
                    </button>
                    <button
                      type="button"
                      aria-pressed={comparingRight}
                      title={tr("设为对比右侧 B")}
                      onClick={() => pickCompare("right", id)}
                      className={cn(
                        "inline-flex h-6 items-center rounded border px-1.5 text-[9px]",
                        comparingRight
                          ? "border-accent/55 bg-accent/15 text-accent"
                          : "border-line bg-panel text-tx3 hover:border-accent/35 hover:text-tx",
                      )}
                    >
                      {tr("对比 B")}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setLinkEvidenceId(id);
                        setDocQuery("");
                      }}
                      className="inline-flex h-6 items-center gap-0.5 rounded border border-line bg-panel px-1.5 text-[9px] text-tx2 hover:border-accent/35 hover:text-tx"
                    >
                      <Link2 size={9} strokeWidth={1.8} />
                      {tr("关联文档")}
                    </button>
                  </div>
                  {isOpen && detail && detail.id === id && (
                    <EvidenceDetailBox
                      detail={detail}
                      onLoadPage={(next) => void loadDetail(id, detail.path, next, false)}
                      onReloadPath={(path) => void loadDetail(id, path, 0, true)}
                    />
                  )}
                </div>
              </div>
            </article>
          );
        })}
      </div>

      <div className="flex shrink-0 items-center gap-1.5 border-t border-line bg-panel px-2.5 py-1.5 text-[9.5px] text-tx3">
        <span className="min-w-0 flex-1 truncate">
          {total > 0
            ? tr("第 {0}-{1} 条，共 {2} 条", pageInfo.from, pageInfo.to, total)
            : tr("共 {0} 条", total)}
        </span>
        <button
          type="button"
          aria-label={tr("上一页")}
          title={tr("上一页")}
          disabled={!pageInfo.hasPrev || loading}
          onClick={() => setOffset((value) => Math.max(0, value - EVIDENCE_PAGE_LIMIT))}
          className="grid h-6 w-6 place-items-center rounded border border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx disabled:opacity-40"
        >
          <ChevronLeft size={12} />
        </button>
        <span className="font-mono text-[9px] text-tx3">
          {pageInfo.page}/{pageInfo.pageCount}
        </span>
        <button
          type="button"
          aria-label={tr("下一页")}
          title={tr("下一页")}
          disabled={!pageInfo.hasNext || loading}
          onClick={() => setOffset((value) => value + EVIDENCE_PAGE_LIMIT)}
          className="grid h-6 w-6 place-items-center rounded border border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx disabled:opacity-40"
        >
          <ChevronRight size={12} />
        </button>
      </div>

      <Dialog
        open={compareOpen}
        onClose={() => setCompareOpen(false)}
        title={tr("证据对比")}
        width={880}
        footer={
          <Button size="sm" onClick={() => setCompareOpen(false)}>
            {tr("关闭窗口")}
          </Button>
        }
      >
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-tx2">
            <span className="shrink-0 font-mono text-tx3">A</span>
            <span className="min-w-0 flex-1 truncate font-mono" title={compareLeft}>{compareLabel(compareLeft)}</span>
            <span className="shrink-0 text-tx3">→</span>
            <span className="shrink-0 font-mono text-tx3">B</span>
            <span className="min-w-0 flex-1 truncate font-mono" title={compareRight}>{compareLabel(compareRight)}</span>
          </div>
          <form
            className="flex items-center gap-1.5"
            onSubmit={(event) => {
              event.preventDefault();
              void runCompare(comparePathInput);
            }}
          >
            <input
              value={comparePathInput}
              onChange={(event) => setComparePathInput(event.target.value)}
              placeholder={tr("对比路径（可选）")}
              aria-label={tr("对比路径")}
              className="h-7 min-w-0 flex-1 rounded border border-line-strong bg-bg px-2 font-mono text-[10px] text-tx outline-none placeholder:text-tx3 focus:border-accent/60"
            />
            <Button size="sm" type="submit" disabled={compareLoading}>
              {tr("重新对比")}
            </Button>
          </form>
          {compareLoading && (
            <div className="flex items-center justify-center gap-1.5 py-8 text-[11px] text-tx3">
              <Loader2 size={13} className="animate-spin text-accent" />
              {tr("正在对比证据…")}
            </div>
          )}
          {compareError && (
            <div className="flex items-start gap-1.5 rounded-md border border-danger/35 bg-danger/10 px-2.5 py-2 text-[10.5px] text-danger">
              <AlertTriangle size={13} className="mt-0.5 shrink-0" />
              <span className="min-w-0 flex-1 break-words">{compareError}</span>
            </div>
          )}
          {compareData && !compareLoading && (
            <>
              {compareData.truncated && (
                <div className="rounded-md border border-amber/35 bg-amber/10 px-2.5 py-1.5 text-[10px] text-amber">
                  {tr("对比内容过长，已截断显示。")}
                </div>
              )}
              <TextDiffView
                oldText={compareData.left}
                newText={compareData.right}
                oldLabel={compareLeft}
                newLabel={compareRight}
                maxHeightClass="max-h-[58vh]"
              />
            </>
          )}
        </div>
      </Dialog>

      <Dialog
        open={Boolean(linkEvidenceId)}
        onClose={() => setLinkEvidenceId("")}
        title={tr("关联已有文档")}
        description={tr("选择要关联到证据 {0} 的文档", linkEvidenceId)}
        width={520}
        footer={
          <Button size="sm" onClick={() => setLinkEvidenceId("")}>
            {tr("关闭窗口")}
          </Button>
        }
      >
        <div className="space-y-2">
          <label className="flex h-8 items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 focus-within:border-accent/60">
            <Search size={12} strokeWidth={1.7} className="shrink-0" />
            <input
              value={docQuery}
              onChange={(event) => setDocQuery(event.target.value)}
              placeholder={tr("搜索文档标题 / 站点")}
              aria-label={tr("搜索文档")}
              className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
            />
          </label>
          {docsLoading && (
            <div className="flex items-center justify-center gap-1.5 py-5 text-[10.5px] text-tx3">
              <Loader2 size={12} className="animate-spin text-accent" />
              {tr("加载中…")}
            </div>
          )}
          {docError && (
            <div className="flex items-start gap-1.5 rounded-md border border-danger/35 bg-danger/10 px-2 py-1.5 text-[10px] text-danger">
              <AlertTriangle size={12} className="mt-0.5 shrink-0" />
              <span className="min-w-0 flex-1 break-words">{docError}</span>
            </div>
          )}
          {!docsLoading && !docError && docOptions.length === 0 && (
            <p className="py-4 text-center text-[10.5px] text-tx3">{tr("没有可用文档，请先在文档库创建。")}</p>
          )}
          <div className="max-h-[320px] space-y-1 overflow-auto">
            {docOptions.map((doc) => {
              const linked = Boolean(linkItem?.documents?.some((entry) => entry.id === doc.id));
              const busy = linkBusyDocId === doc.id;
              return (
                <div
                  key={doc.id}
                  className="flex items-center gap-2 rounded-md border border-line bg-panel px-2 py-1.5"
                >
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-[11px] font-medium text-tx">{doc.title || doc.id}</div>
                    <div className="truncate font-mono text-[9px] text-tx3">{doc.site || doc.id}</div>
                  </div>
                  <button
                    type="button"
                    disabled={!linkItem || busy}
                    onClick={() =>
                      linkItem &&
                      void setDocumentLink(linkItem, { id: doc.id, title: doc.title || doc.id }, !linked)
                    }
                    className={cn(
                      "inline-flex h-6 shrink-0 items-center gap-1 rounded border px-1.5 text-[9.5px] font-medium disabled:opacity-45",
                      linked
                        ? "border-line-strong bg-panel2 text-tx2 hover:border-danger/40 hover:text-danger"
                        : "border-accent/45 bg-accent/12 text-accent hover:bg-accent/20",
                    )}
                  >
                    {busy ? (
                      <Loader2 size={10} className="animate-spin" />
                    ) : linked ? (
                      <Unlink size={10} strokeWidth={1.8} />
                    ) : (
                      <Link2 size={10} strokeWidth={1.8} />
                    )}
                    {linked ? tr("取消关联") : tr("关联")}
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      </Dialog>
    </div>
  );
}

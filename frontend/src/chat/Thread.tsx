import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  AlertOctagon,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  BookOpen,
  ChevronDown,
  ChevronUp,
  CircleStop,
  ExternalLink,
  FolderGit2,
  GitBranch,
  Loader2,
  Minimize2,
  PauseCircle,
  Search,
  X,
} from "lucide-react";
import { useUi } from "@/stores/ui";
import { useRunSlice, type ContextCompactionInfo, type SiteMemoryDoc } from "@/stores/events";
import type { ForkedFromInfo, StopReasonInfo } from "@/lib/types";
import { useTurnViews } from "./eventsView";
import { loadOlderHistory } from "./runHistory";
import { TurnCard } from "./TurnCard";

export const THREAD_VIRTUALIZE_THRESHOLD = 40;
const THREAD_TURN_GAP_PX = 20;

export function shouldVirtualizeThread(itemCount: number, hasFindQuery = false): boolean {
  return !hasFindQuery && itemCount > THREAD_VIRTUALIZE_THRESHOLD;
}

function stopReasonHeading(info: StopReasonInfo): string {
  switch (info.code) {
    case "user_stopped":
      return tr("任务已手动停止");
    case "budget_exceeded":
      return tr("触及预算上限，任务已暂停");
    case "max_steps":
      return tr("达到最大步数上限，任务已暂停");
    case "max_tokens_truncated":
      return tr("输出触及长度上限，任务已停止");
    case "empty_turn":
      return tr("模型返回空回复，任务已停止");
    case "server_restarted":
      return tr("服务重启导致任务中断");
    case "validation_failed":
      return tr("验收未通过");
    case "runtime_error":
    default:
      return tr("任务执行异常中断");
  }
}

function StopReasonBanner({ info }: { info: StopReasonInfo }) {
  const isDanger =
    info.code === "runtime_error" ||
    info.code === "max_tokens_truncated" ||
    info.code === "empty_turn";
  const isAmber =
    info.code === "budget_exceeded" ||
    info.code === "max_steps" ||
    info.code === "server_restarted" ||
    info.code === "validation_failed";

  const cardCls = isDanger
    ? "border-[var(--jh-rose-line)] bg-[var(--jh-rose-soft)]"
    : isAmber
      ? "border-[var(--jh-amber-line)] bg-[linear-gradient(180deg,var(--jh-amber-soft),transparent)]"
      : "border-line-strong bg-panel2/80";
  const headCls = isDanger ? "text-danger" : isAmber ? "text-amber" : "text-tx2";

  return (
    <div
      data-stop-reason-card
      data-stop-code={info.code}
      role="status"
      className={`rounded-[10px] border px-3.5 py-2.5 ${cardCls}`}
    >
      <div className={`flex flex-wrap items-center gap-1.5 text-[11.5px] font-medium ${headCls}`}>
        {isDanger ? (
          <AlertOctagon size={14} strokeWidth={1.8} className="shrink-0" />
        ) : info.code === "budget_exceeded" || info.code === "max_steps" ? (
          <PauseCircle size={14} strokeWidth={1.8} className="shrink-0" />
        ) : isAmber ? (
          <AlertTriangle size={14} strokeWidth={1.8} className="shrink-0" />
        ) : (
          <CircleStop size={14} strokeWidth={1.8} className="shrink-0" />
        )}
        <span>{stopReasonHeading(info)}</span>
        {info.errorType && (
          <span className="rounded border border-danger/25 bg-danger/10 px-1.5 py-px font-mono text-[9.5px] text-danger/90">
            {info.errorType}
          </span>
        )}
      </div>
      <p className="mt-1 whitespace-pre-wrap text-[12px] leading-relaxed text-tx [overflow-wrap:anywhere]">
        {info.message}
      </p>
      {info.hint && (
        <p className="mt-1 text-[11px] leading-relaxed text-tx3 [overflow-wrap:anywhere]">
          {info.hint}
        </p>
      )}
    </div>
  );
}

function fmtCompactTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n < 1000) return String(Math.round(n));
  if (n < 1_000_000) return `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

function ContextCompactionBanner({ info }: { info: ContextCompactionInfo }) {
  const [open, setOpen] = useState(false);
  const triggerLabel =
    info.trigger === "overflow_recovery"
      ? tr("超限自愈压缩")
      : info.trigger === "manual"
        ? tr("手动压缩上下文")
        : tr("上下文已自动压缩");
  const hasTokenDelta = info.preTokens > 0 && info.postTokens > 0;
  const hasSummary = Boolean(info.summary);
  const metaText = `${tr("已折叠前 {0} 条历史消息", info.coveredMessages)}${
    hasTokenDelta ? ` · ${fmtCompactTokens(info.preTokens)} → ${fmtCompactTokens(info.postTokens)}` : ""
  }${info.compactionCount > 1 ? ` · ×${info.compactionCount}` : ""}`;

  const headerInner = (
    <>
      <div className="flex min-w-0 items-center gap-1.5">
        <Minimize2 size={12} strokeWidth={1.8} className="shrink-0 text-accent" aria-hidden="true" />
        <span className="shrink-0 whitespace-nowrap font-medium text-tx">{triggerLabel}</span>
      </div>
      <span className="min-w-[min(160px,100%)] flex-1 truncate text-[10.5px] text-tx3" title={metaText}>
        {metaText}
      </span>
      {hasSummary && (
        <span className="ml-auto inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-[10px] text-accent">
          <span>{open ? tr("收起摘要") : tr("查看摘要")}</span>
          {open ? <ChevronUp size={12} aria-hidden="true" /> : <ChevronDown size={12} aria-hidden="true" />}
        </span>
      )}
    </>
  );

  return (
    <div
      data-compaction-banner
      className="min-w-0 overflow-hidden rounded-xl border border-accent/25 bg-accent/6 text-[11px] text-tx2"
    >
      {hasSummary ? (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex w-full flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2 text-left transition-colors hover:bg-accent/8"
        >
          {headerInner}
        </button>
      ) : (
        <div className="flex w-full flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2">
          {headerInner}
        </div>
      )}
      {open && hasSummary && (
        <div className="max-h-56 overflow-auto border-t border-accent/18 px-3 py-2 text-[11px] leading-relaxed text-tx2 whitespace-pre-wrap [overflow-wrap:anywhere]">
          {info.summary}
        </div>
      )}
    </div>
  );
}

function ForkOriginBanner({ runId, info }: { runId: string; info: ForkedFromInfo }) {
  const openRun = useUi((s) => s.openRun);
  const sourceDeleted = info.source_exists === false;
  const labelTitle = info.title || info.run_id;
  return (
    <div
      data-fork-origin-banner
      data-source-deleted={sourceDeleted ? "1" : "0"}
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-accent/25 bg-accent/[0.06] px-3 py-2 text-[11px] text-tx2"
    >
      <div className="flex min-w-0 items-center gap-1.5">
        <GitBranch size={12.5} strokeWidth={1.8} className="shrink-0 text-accent" aria-hidden="true" />
        <span className="truncate">
          {bilingual("分支自「", "Branched from \"")}
          <strong className="font-medium text-tx">{labelTitle}</strong>
          {bilingual(`」第 ${info.round_index} 轮`, `\" · Turn ${info.round_index}`)}
        </span>
      </div>
      {sourceDeleted ? (
        <span className="inline-flex shrink-0 items-center gap-1 rounded-md border border-amber/30 bg-amber/10 px-2 py-0.5 text-[10px] text-amber">
          <AlertTriangle size={10.5} strokeWidth={1.8} />
          {bilingual("原任务已删除 · 仅保留已分支记录", "Source task deleted")}
        </span>
      ) : (
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => openRun(info.run_id)}
            className="inline-flex items-center gap-1 rounded-md border border-line-strong bg-panel/80 px-2 py-0.5 text-[10.5px] text-tx2 transition-colors hover:border-accent/45 hover:text-tx"
          >
            <ExternalLink size={10.5} strokeWidth={1.8} />
            {bilingual("查看原任务", "View source")}
          </button>
          <button
            type="button"
            data-open-source-files
            onClick={() => {
              window.dispatchEvent(new CustomEvent("jh:open-source-files-picker", { detail: { runId } }));
            }}
            className="inline-flex items-center gap-1 rounded-md border border-teal/35 bg-teal/10 px-2 py-0.5 text-[10.5px] text-teal transition-colors hover:border-teal/60 hover:bg-teal/15"
          >
            <FolderGit2 size={10.5} strokeWidth={1.8} />
            {bilingual("引用来源文件", "Reference source files")}
          </button>
        </div>
      )}
    </div>
  );
}

function SiteMemoryBanner({ docs }: { docs: SiteMemoryDoc[] }) {
  if (!docs.length) return null;
  return (
    <div
      data-site-memory-banner
      className="flex min-w-0 flex-wrap items-center gap-1.5 rounded-xl border border-teal/25 bg-teal/[0.06] px-3 py-2 text-[11px] text-tx2"
    >
      <BookOpen size={12} strokeWidth={1.8} className="shrink-0 text-teal" aria-hidden="true" />
      <span className="shrink-0 font-medium text-tx">{tr("已自动挂载站点历史经验")}</span>
      <div className="flex min-w-0 flex-wrap items-center gap-1">
        {docs.map((doc) => (
          <button
            key={doc.id}
            type="button"
            onClick={() => useUi.getState().openDocument(doc.id)}
            title={`${doc.site ? `[${doc.site}] ` : ""}${doc.title}`}
            className="inline-flex max-w-[240px] items-center gap-1 truncate rounded-md border border-teal/30 bg-panel/80 px-1.5 py-0.5 text-[10px] text-tx2 transition-colors hover:border-teal/55 hover:text-tx"
          >
            {doc.site && <span className="shrink-0 font-mono text-[9.5px] text-teal">{doc.site}</span>}
            <span className="truncate">{doc.title}</span>
          </button>
        ))}
      </div>
    </div>
  );
}

export const Thread = memo(function Thread({ runId, findOpen, children }: { runId: string; findOpen: boolean; children?: ReactNode }) {
  const { turns } = useTurnViews(runId);
  const slice = useRunSlice(runId);
  const scroller = useRef<HTMLDivElement>(null);
  const topBannersRef = useRef<HTMLDivElement>(null);
  const virtualListRef = useRef<HTMLDivElement>(null);
  const [stick, setStick] = useState(true);
  const [scrollMargin, setScrollMargin] = useState(0);
  const setFindPane = useUi((state) => state.setFindPane);
  const [query, setQuery] = useState("");
  const [matchIndex, setMatchIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  const anchorRef = useRef<{ scrollHeight: number; scrollTop: number; firstId: string } | null>(null);
  const lastScrollTopRef = useRef(0);
  const initialSettledRef = useRef(false);
  const prevLoadingOlderRef = useRef(false);
  const findLoadedRef = useRef(false);
  const touchStartYRef = useRef<number | null>(null);
  const stickScrollRafRef = useRef<number | null>(null);

  const hasMoreHistory = Boolean(slice?.historyWindow?.hasMore);
  const remainingRounds = slice?.historyWindow?.remainingRounds ?? 0;
  const loadingOlder = Boolean(slice?.loadingOlder);
  const loadingInitial = Boolean(slice?.loadingInitial && !turns.length);

  const [matches, setMatches] = useState<Range[]>([]);
  const active = Math.min(matchIndex, Math.max(0, matches.length - 1));
  const step = (direction: number) => {
    if (matches.length) setMatchIndex((active + direction + matches.length) % matches.length);
  };

  useLayoutEffect(() => {
    anchorRef.current = null;
    lastScrollTopRef.current = 0;
    initialSettledRef.current = false;
    prevLoadingOlderRef.current = false;
    findLoadedRef.current = false;
    touchStartYRef.current = null;
    setStick(true);
    setScrollMargin(0);
  }, [runId]);

  const visible = turns;
  const hasFindQuery = findOpen && query.trim().length > 0;
  const virtualizeTurns = shouldVirtualizeThread(visible.length, hasFindQuery);

  const turnVirtualizer = useVirtualizer({
    count: virtualizeTurns ? visible.length : 0,
    getScrollElement: () => scroller.current,
    getItemKey: (index) => visible[index]?.id ?? index,
    estimateSize: (index) => {
      const turn = visible[index];
      if (!turn) return 180;
      return turn.role === "user" ? 96 : 180 + Math.min(240, turn.tools.length * 44);
    },
    overscan: 6,
    gap: THREAD_TURN_GAP_PX,
    scrollMargin,
  });

  const virtualTotalSize = virtualizeTurns ? turnVirtualizer.getTotalSize() : 0;

  const hasTopBanners = Boolean(
    hasMoreHistory ||
      slice?.forkedFrom ||
      slice?.compaction ||
      (slice?.siteMemories && slice.siteMemories.length > 0),
  );

  useLayoutEffect(() => {
    if (!virtualizeTurns) return;
    const syncMargin = () => {
      const scrollEl = scroller.current;
      const listEl = virtualListRef.current;
      if (!scrollEl || !listEl) return;
      const next = Math.max(
        0,
        Math.round(listEl.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top + scrollEl.scrollTop),
      );
      setScrollMargin((prev) => (prev === next ? prev : next));
    };
    syncMargin();
    const bannerEl = topBannersRef.current;
    if (!bannerEl || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(syncMargin);
    observer.observe(bannerEl);
    return () => observer.disconnect();
  }, [
    virtualizeTurns,
    hasTopBanners,
    hasMoreHistory,
    Boolean(slice?.forkedFrom),
    Boolean(slice?.compaction),
    slice?.siteMemories?.length ?? 0,
  ]);

  const triggerLoadOlder = useCallback(() => {
    if (!runId || !hasMoreHistory || loadingOlder) return;
    const el = scroller.current;
    if (el) {
      anchorRef.current = {
        scrollHeight: el.scrollHeight,
        scrollTop: el.scrollTop,
        firstId: visible[0]?.id ?? "",
      };
    }
    setStick(false);
    void loadOlderHistory(runId, { limitRounds: 2 });
  }, [runId, hasMoreHistory, loadingOlder, visible]);

  useLayoutEffect(() => {
    if (findOpen) {
      inputRef.current?.select();
    } else {
      setQuery("");
      setMatchIndex(0);
    }
  }, [findOpen]);

  useEffect(() => {
    if (!findOpen) {
      findLoadedRef.current = false;
      return;
    }
    if (!runId || !hasMoreHistory || findLoadedRef.current) return;
    findLoadedRef.current = true;
    void loadOlderHistory(runId, { loadAll: true });
  }, [findOpen, runId, hasMoreHistory]);

  useEffect(() => {
    const root = scroller.current;
    const needle = query.trim().toLowerCase();
    if (!root || !findOpen || !needle) {
      setMatches([]);
      return;
    }
    const timer = window.setTimeout(() => {
      const ranges: Range[] = [];
      for (const message of root.querySelectorAll("[data-message]")) {
        const walker = document.createTreeWalker(message, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
          const text = node.textContent?.toLowerCase() ?? "";
          for (let start = text.indexOf(needle); start !== -1; start = text.indexOf(needle, start + needle.length)) {
            const range = new Range();
            range.setStart(node, start);
            range.setEnd(node, start + needle.length);
            ranges.push(range);
          }
        }
      }
      setMatches(ranges);
      if (CSS.highlights) {
        CSS.highlights.set("conversation", new Highlight(...ranges));
      }
    }, 140);
    return () => {
      window.clearTimeout(timer);
      if (CSS.highlights) CSS.highlights.delete("conversation");
    };
  }, [turns, query, findOpen]);

  useLayoutEffect(() => {
    const range = matches[active];
    const root = scroller.current;
    if (!range || !root || !findOpen) return;
    root.scrollTop += range.getBoundingClientRect().top - root.getBoundingClientRect().top - root.clientHeight / 2;
    if (CSS.highlights) {
      CSS.highlights.set("current-match", new Highlight(range));
      return () => { CSS.highlights.delete("current-match"); };
    }
    const message = range.startContainer.parentElement?.closest<HTMLElement>("[data-message]");
    if (message) message.dataset.match = "true";
    return () => { if (message) delete message.dataset.match; };
  }, [matches, active, findOpen]);

  const onScroll = () => {
    const el = scroller.current;
    if (!el) return;
    const prevTop = lastScrollTopRef.current;
    const curTop = el.scrollTop;
    const scrollingUp = curTop < prevTop;
    lastScrollTopRef.current = curTop;

    const near = el.scrollHeight - curTop - el.clientHeight < 80;
    setStick(near);

    if (
      initialSettledRef.current &&
      scrollingUp &&
      curTop <= 80 &&
      hasMoreHistory &&
      !loadingOlder
    ) {
      triggerLoadOlder();
    }
  };

  const onWheel = (event: React.WheelEvent<HTMLDivElement>) => {
    const el = scroller.current;
    if (!el || !hasMoreHistory || loadingOlder) return;
    if (event.deltaY < -10 && el.scrollTop <= 4) {
      triggerLoadOlder();
    }
  };

  const onTouchStart = (event: React.TouchEvent<HTMLDivElement>) => {
    const el = scroller.current;
    if (!el || el.scrollTop > 4) {
      touchStartYRef.current = null;
      return;
    }
    touchStartYRef.current = event.touches[0]?.clientY ?? null;
  };

  const onTouchMove = (event: React.TouchEvent<HTMLDivElement>) => {
    const startY = touchStartYRef.current;
    const el = scroller.current;
    if (startY === null || !el || !hasMoreHistory || loadingOlder) return;
    const curY = event.touches[0]?.clientY ?? startY;
    if (el.scrollTop <= 2 && curY - startY > 36) {
      touchStartYRef.current = null;
      triggerLoadOlder();
    }
  };

  const onTouchEnd = () => {
    touchStartYRef.current = null;
  };

  useLayoutEffect(() => {
    const el = scroller.current;
    const wasLoadingOlder = prevLoadingOlderRef.current;
    prevLoadingOlderRef.current = loadingOlder;
    if (!el) return;

    // Capture scroll anchor whenever older history load starts while not bottom-sticking (including ⌘F or Inspector).
    if (loadingOlder && !wasLoadingOlder && !anchorRef.current && (!stick || findOpen) && visible.length > 0) {
      anchorRef.current = {
        scrollHeight: el.scrollHeight,
        scrollTop: el.scrollTop,
        firstId: visible[0]?.id ?? "",
      };
    }

    const anchor = anchorRef.current;
    if (anchor) {
      const currentFirstId = visible[0]?.id ?? "";
      if (currentFirstId && currentFirstId !== anchor.firstId) {
        if (virtualizeTurns) {
          const anchorIdx = visible.findIndex((item) => item.id === anchor.firstId);
          if (anchorIdx >= 0) {
            turnVirtualizer.scrollToIndex(anchorIdx, { align: "start" });
          } else {
            const delta = el.scrollHeight - anchor.scrollHeight;
            el.scrollTop = Math.max(0, anchor.scrollTop + delta);
          }
        } else {
          const delta = el.scrollHeight - anchor.scrollHeight;
          el.scrollTop = Math.max(0, anchor.scrollTop + delta);
        }
        lastScrollTopRef.current = el.scrollTop;
        // During multi-page `loadAll`, keep re-anchoring after each intermediate page until all pages finish.
        anchorRef.current = loadingOlder
          ? { scrollHeight: el.scrollHeight, scrollTop: el.scrollTop, firstId: currentFirstId }
          : null;
        return;
      }
      if (!loadingOlder) {
        anchorRef.current = null;
      }
      return;
    }
    if (!stick || findOpen) return;
    if (!initialSettledRef.current) {
      if (virtualizeTurns && visible.length > 0) {
        turnVirtualizer.scrollToIndex(visible.length - 1, { align: "end" });
      }
      el.scrollTop = el.scrollHeight;
      lastScrollTopRef.current = el.scrollTop;
      if (turns.length > 0) initialSettledRef.current = true;
      return;
    }
    if (stickScrollRafRef.current !== null) return;
    stickScrollRafRef.current = window.requestAnimationFrame(() => {
      stickScrollRafRef.current = null;
      const cur = scroller.current;
      if (!cur) return;
      if (virtualizeTurns && visible.length > 0) {
        turnVirtualizer.scrollToIndex(visible.length - 1, { align: "end" });
      }
      cur.scrollTop = cur.scrollHeight;
      lastScrollTopRef.current = cur.scrollTop;
    });
  }, [turns, visible, slice?.stopReason, stick, findOpen, loadingOlder, virtualizeTurns, virtualTotalSize, turnVirtualizer]);

  useEffect(() => () => {
    if (stickScrollRafRef.current !== null) {
      window.cancelAnimationFrame(stickScrollRafRef.current);
      stickScrollRafRef.current = null;
    }
  }, []);

  const toolsRevision = slice?.toolsRevision ?? 0;
  const turnsRef = useRef(turns);
  turnsRef.current = turns;
  // Recompute `allRunTools` only when tool calls or turn count change — never on every text delta —
  // so `memo(TurnCard)` and `MiniBrowserCard` avoid 60fps re-renders while streaming.
  const { lastAssistantId, allRunTools, roundByTurnId, totalRounds } = useMemo(() => {
    const list = turnsRef.current;
    let lastId = "";
    const tools: (typeof list)[number]["tools"] = [];
    const roundMap = new Map<string, number>();
    let curRound = slice?.historyWindow?.roundStart ?? 0;
    for (let i = 0; i < list.length; i += 1) {
      const t = list[i];
      if (t.role === "user" && !t.steered) {
        curRound += 1;
        roundMap.set(t.id, curRound);
      } else if (t.role === "assistant") {
        lastId = t.id;
        if (curRound > 0) roundMap.set(t.id, curRound);
        if (t.tools.length) tools.push(...t.tools);
      }
    }
    const tot = Math.max(curRound, slice?.historyWindow?.totalRounds ?? 0);
    return { lastAssistantId: lastId, allRunTools: tools, roundByTurnId: roundMap, totalRounds: tot };
  }, [runId, turns.length, toolsRevision, slice?.historyWindow?.roundStart, slice?.historyWindow?.totalRounds]);
  const runIsOpen = slice?.status === "running" || slice?.status === "waiting_for_human";

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {findOpen && (
        <div className="absolute right-2 top-2 z-10 flex max-w-[calc(100%-16px)] items-center gap-1 rounded-lg border border-line-strong bg-[var(--jh-popover)] p-1 shadow-[var(--shadow-overlay)] transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
          <Search size={13} className="ml-1 shrink-0 text-tx3" />
          <input
            ref={inputRef}
            type="search"
            aria-label={tr("查找当前会话")}
            value={query}
            onChange={(event) => { setQuery(event.target.value); setMatchIndex(0); }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); step(event.shiftKey ? -1 : 1); }
            }}
            placeholder={tr("查找当前会话…")}
            className="min-h-6 max-sm:min-h-8 w-[180px] min-w-0 bg-transparent px-1 text-[11px] outline-none placeholder:text-tx3"
          />
          <span aria-live="polite" className="min-w-[36px] text-center text-[9px] text-tx3">{matches.length ? `${active + 1}/${matches.length}` : query ? "0/0" : "—"}</span>
          <button type="button" aria-label={tr("上一个匹配")} onClick={() => step(-1)} className="grid h-6 w-6 place-items-center rounded hover:bg-accent/10"><ChevronUp size={13} /></button>
          <button type="button" aria-label={tr("下一个匹配")} onClick={() => step(1)} className="grid h-6 w-6 place-items-center rounded hover:bg-accent/10"><ChevronDown size={13} /></button>
          <button type="button" aria-label={tr("关闭查找")} onClick={() => setFindPane("")} className="grid h-6 w-6 place-items-center rounded hover:bg-accent/10"><X size={13} /></button>
        </div>
      )}
      {!runId ? children : (
        <div
          ref={scroller}
          onScroll={onScroll}
          onWheel={onWheel}
          onTouchStart={onTouchStart}
          onTouchMove={onTouchMove}
          onTouchEnd={onTouchEnd}
          className="flex-1 overflow-auto px-0 pb-2 pt-5 [overflow-anchor:none]"
          role="log"
          aria-live="polite"
        >
          <div className="mx-auto flex max-w-[780px] flex-col gap-5 px-3 sm:px-5">
            {hasTopBanners && (
              <div ref={topBannersRef} className="flex flex-col gap-5">
                {hasMoreHistory && (
                  <button
                    type="button"
                    data-load-older-history
                    disabled={loadingOlder}
                    onClick={triggerLoadOlder}
                    className="inline-flex items-center gap-1.5 self-center rounded-full border border-line bg-panel2/80 px-3 py-1 text-[11px] text-tx2 transition-colors hover:border-accent/40 hover:bg-panel hover:text-tx disabled:opacity-65"
                  >
                    {loadingOlder ? (
                      <>
                        <Loader2 size={12} className="animate-spin text-accent" aria-hidden="true" />
                        <span>{tr("正在加载更早会话…")}</span>
                      </>
                    ) : (
                      <>
                        <ArrowUp size={12} strokeWidth={1.8} className="text-tx3" aria-hidden="true" />
                        <span>{tr("上拉或点击加载更早的 {0} 轮历史会话", remainingRounds)}</span>
                      </>
                    )}
                  </button>
                )}
                {slice?.forkedFrom && <ForkOriginBanner runId={runId} info={slice.forkedFrom} />}
                {slice?.compaction && <ContextCompactionBanner info={slice.compaction} />}
                {slice?.siteMemories && slice.siteMemories.length > 0 && (
                  <SiteMemoryBanner docs={slice.siteMemories} />
                )}
              </div>
            )}
            {virtualizeTurns ? (
              <div
                ref={virtualListRef}
                data-thread-virtualized="true"
                style={{ height: `${virtualTotalSize}px`, position: "relative", width: "100%" }}
              >
                {turnVirtualizer.getVirtualItems().map((vRow) => {
                  const idx = vRow.index;
                  const turn = visible[idx];
                  if (!turn) return null;
                  const isLatestAsst = turn.role === "assistant" && turn.id === lastAssistantId;
                  const turnRound = roundByTurnId.get(turn.id) ?? 0;
                  const canForkTurn =
                    turn.role === "assistant" &&
                    turnRound > 0 &&
                    !(runIsOpen && turnRound >= totalRounds);
                  return (
                    <div
                      key={turn.id}
                      data-index={idx}
                      ref={turnVirtualizer.measureElement}
                      style={{
                        position: "absolute",
                        top: 0,
                        left: 0,
                        width: "100%",
                        transform: `translateY(${vRow.start - turnVirtualizer.options.scrollMargin}px)`,
                      }}
                      className="min-w-0"
                    >
                      <TurnCard
                        turn={turn}
                        runId={runId}
                        activity={turn === turns.at(-1) && slice?.status === "running" ? slice.activity : undefined}
                        waiting={turn === turns.at(-1) && slice?.status === "waiting_for_human"}
                        isLatestAssistant={isLatestAsst}
                        allRunTools={isLatestAsst ? allRunTools : undefined}
                        roundIndex={turnRound}
                        canFork={canForkTurn}
                      />
                    </div>
                  );
                })}
              </div>
            ) : (
              visible.map((turn, idx) => {
                const isLastTurn = idx === visible.length - 1;
                const isLatestAsst = turn.role === "assistant" && turn.id === lastAssistantId;
                const deferPaint = !findOpen && !isLastTurn && !isLatestAsst;
                const turnRound = roundByTurnId.get(turn.id) ?? 0;
                const canForkTurn =
                  turn.role === "assistant" &&
                  turnRound > 0 &&
                  !(runIsOpen && turnRound >= totalRounds);
                return (
                  <div
                    key={turn.id}
                    className={deferPaint ? "min-w-0 [content-visibility:auto] [contain-intrinsic-size:auto_180px]" : "min-w-0"}
                  >
                    <TurnCard
                      turn={turn}
                      runId={runId}
                      activity={turn === turns.at(-1) && slice?.status === "running" ? slice.activity : undefined}
                      waiting={turn === turns.at(-1) && slice?.status === "waiting_for_human"}
                      isLatestAssistant={isLatestAsst}
                      allRunTools={isLatestAsst ? allRunTools : undefined}
                      roundIndex={turnRound}
                      canFork={canForkTurn}
                    />
                  </div>
                );
              })
            )}
            {slice?.stopReason &&
              (slice.status === "stopped" ||
                slice.status === "error" ||
                slice.status === "validation_failed" ||
                slice.stopReason.code === "max_steps") && (
                <StopReasonBanner info={slice.stopReason} />
              )}
            {loadingInitial && (
              <div className="flex items-center justify-center gap-2 py-12 text-[11.5px] text-tx3">
                <Loader2 size={14} className="animate-spin text-accent" aria-hidden="true" />
                <span>{tr("正在加载最新对话…")}</span>
              </div>
            )}
            {!loadingInitial && !turns.length && (
              <div className="py-10 text-center text-[11.5px] text-tx3">{tr("还没有任何轮次，先发一条指令吧。")}</div>
            )}
          </div>
        </div>
      )}
      {!stick && (
        <button
          type="button"
          onClick={() => {
            setStick(true);
            if (virtualizeTurns && visible.length > 0) {
              turnVirtualizer.scrollToIndex(visible.length - 1, { align: "end" });
            }
            const el = scroller.current;
            if (el) {
              el.scrollTop = el.scrollHeight;
              lastScrollTopRef.current = el.scrollTop;
            }
          }}
          className="absolute bottom-2.5 right-3 z-[8] flex items-center gap-1 whitespace-nowrap rounded-full border border-line-strong bg-[var(--jh-popover)] px-2.5 py-1 text-[10.5px] text-tx2 shadow-[var(--shadow-overlay)] sm:bottom-2 sm:left-1/2 sm:right-auto sm:-translate-x-1/2"
        >
          <ArrowDown size={12} strokeWidth={1.8} />
          {tr("回到底部")}
        </button>
      )}
    </div>
  );
});

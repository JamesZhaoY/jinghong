import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { DndContext, PointerSensor, useSensor, useSensors, type DragEndEvent, type DragStartEvent } from "@dnd-kit/core";
import { Plus, Search, PanelLeftClose, FolderPlus } from "lucide-react";
import { buildSyncedUrl, useUi } from "@/stores/ui";
import { useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";
import { get } from "@/lib/api";
import { copyText } from "@/lib/format";
import type { Folder, RunMeta } from "@/lib/types";
import { Button, IconButton, Input } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { FolderGroup } from "@/sessions/FolderGroup";
import { ContextMenu, icons, type MenuAction } from "@/sessions/ContextMenu";

type Tab = "active" | "archived";
const EMPTY_FOLDER_RUNS: RunMeta[] = [];

export function SessionSidebar() {
  const activeRunId = useUi((s) => s.activeRunId);
  const draftFolderId = useUi((s) => s.draftFolderId);
  const openRun = useUi((s) => s.openRun);
  const addPane = useUi((s) => s.addPane);
  const toggleSidebarAdaptive = useUi((s) => s.toggleSidebarAdaptive);
  const sidebarWidth = useUi((s) => s.sidebarWidth);
  const setSidebarWidth = useUi((s) => s.setSidebarWidth);
  const mobileSidebarOpen = useUi((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useUi((s) => s.setMobileSidebarOpen);

  const runs = useRuns((s) => s.runs);
  const folders = useRuns((s) => s.folders);
  const load = useRuns((s) => s.load);
  const loadMore = useRuns((s) => s.loadMore);
  const loading = useRuns((s) => s.loading);
  const loadingMore = useRuns((s) => s.loadingMore);
  const runsLimit = useRuns((s) => s.limit);
  const totalActive = useRuns((s) => s.totalActive);
  const patchRun = useRuns((s) => s.patchRun);
  const removeRun = useRuns((s) => s.removeRun);
  const autoTitle = useRuns((s) => s.autoTitle);
  const moveFolder = useRuns((s) => s.moveFolder);
  const createFolder = useRuns((s) => s.createFolder);
  const renameFolder = useRuns((s) => s.renameFolder);
  const deleteFolder = useRuns((s) => s.deleteFolder);

  const [tab, setTab] = useState<Tab>("active");
  const [statusFilter, setStatusFilter] = useState<"all" | "pending" | "done">("all");
  const [query, setQuery] = useState("");
  const [visibleCount, setVisibleCount] = useState(40);
  const [archivedRuns, setArchivedRuns] = useState<RunMeta[]>([]);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [menu, setMenu] = useState<{ x: number; y: number; actions: MenuAction[] } | null>(null);
  const [renaming, setRenaming] = useState<{ kind: "run" | "folder"; id: string; value: string } | null>(null);
  const [folderDialog, setFolderDialog] = useState(false);
  const [folderName, setFolderName] = useState("");
  const [draggingFromFolder, setDraggingFromFolder] = useState(false);
  const { confirm, confirmNode } = useConfirm();
  const rootRef = useRef<HTMLElement>(null);
  const cleanupDragRef = useRef<(() => void) | null>(null);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 4 } }));

  useEffect(() => {
    cleanupDragRef.current?.();
  }, [mobileSidebarOpen]);

  useEffect(() => () => {
    cleanupDragRef.current?.();
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const [remoteHits, setRemoteHits] = useState<RunMeta[] | null>(null);
  const [sidebarRefreshTick, setSidebarRefreshTick] = useState(0);
  const bumpSidebarLists = () => setSidebarRefreshTick((n) => n + 1);

  useEffect(() => {
    if (tab !== "archived") return;
    let alive = true;
    get<{ runs?: RunMeta[] }>("/api/agent/runs?archived=1&limit=200")
      .then((d) => {
        if (alive) setArchivedRuns(Array.isArray(d.runs) ? d.runs : []);
      })
      .catch(() => {
        if (alive) setArchivedRuns([]);
      });
    return () => {
      alive = false;
    };
  }, [tab, sidebarRefreshTick]);

  useEffect(() => {
    const clean = query.trim();
    setRemoteHits(null);
    if (!clean) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      useRuns
        .getState()
        .searchRemote(clean, { archived: tab === "archived", signal: controller.signal })
        .then((list) => {
          if (!controller.signal.aborted) setRemoteHits(list);
        })
        .catch(() => {
          if (!controller.signal.aborted) setRemoteHits(null);
        });
    }, 220);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [query, tab, sidebarRefreshTick]);

  useEffect(() => {
    const onF2 = (e: KeyboardEvent) => {
      if (e.key !== "F2" || e.isComposing || e.defaultPrevented) return;
      const el = document.activeElement;
      if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || (el as HTMLElement | null)?.isContentEditable) {
        return;
      }
      if (!activeRunId) return;
      const cur = (tab === "archived" ? archivedRuns : runs).find((r) => r.id === activeRunId);
      if (!cur) return;
      e.preventDefault();
      setRenaming({ kind: "run", id: cur.id, value: cur.title ?? "" });
    };
    window.addEventListener("keydown", onF2);
    return () => window.removeEventListener("keydown", onF2);
  }, [activeRunId, tab, archivedRuns, runs]);

  const source = tab === "archived" ? archivedRuns : runs;

  useEffect(() => {
    setVisibleCount(40);
  }, [tab, query, statusFilter]);

  const matchesStatus = useCallback((r: RunMeta, f: "all" | "pending" | "done") => {
    if (f === "pending") return r.status === "waiting_for_human" || r.status === "validation_failed";
    if (f === "done") return r.status === "completed";
    return true;
  }, []);

  const statusCounts = useMemo(() => {
    let pending = 0;
    let done = 0;
    for (const r of source) {
      if (r.status === "waiting_for_human" || r.status === "validation_failed") pending += 1;
      else if (r.status === "completed") done += 1;
    }
    return { pending, done };
  }, [source]);

  const statusScoped = useMemo(
    () => (statusFilter === "all" ? source : source.filter((r) => matchesStatus(r, statusFilter))),
    [source, statusFilter, matchesStatus],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return statusScoped;
    if (remoteHits !== null) {
      return statusFilter === "all" ? remoteHits : remoteHits.filter((r) => matchesStatus(r, statusFilter));
    }
    return statusScoped.filter((r) => String(r.title ?? "").toLowerCase().includes(q) || r.id.toLowerCase().includes(q));
  }, [statusScoped, query, remoteHits, statusFilter, matchesStatus]);

  const visibleFiltered = useMemo(() => {
    if (filtered.length <= visibleCount) return filtered;
    const head = filtered.slice(0, visibleCount);
    if (activeRunId && !head.some((r) => r.id === activeRunId)) {
      const activeItem = filtered.find((r) => r.id === activeRunId);
      if (activeItem) return [...head, activeItem];
    }
    return head;
  }, [filtered, visibleCount, activeRunId]);

  const hasMoreLocal = filtered.length > visibleCount;
  const hasMoreRemote =
    tab === "active" && !query.trim() && runs.length < totalActive && runsLimit < 200;

  const groups = useMemo(() => {
    const byFolder = new Map<string, RunMeta[]>();
    for (const f of folders) byFolder.set(f.id, []);
    const loose: RunMeta[] = [];
    for (const r of visibleFiltered) {
      const fid = String(r.folder_id ?? "");
      if (fid && byFolder.has(fid)) byFolder.get(fid)!.push(r);
      else loose.push(r);
    }
    return { byFolder, loose };
  }, [visibleFiltered, folders]);

  const onDragStart = (e: DragStartEvent) => {
    const runId = String(e.active.data.current?.runId ?? "");
    const run = source.find((item) => item.id === runId);
    setDraggingFromFolder(Boolean(run?.folder_id));
  };

  const onDragEnd = async (e: DragEndEvent) => {
    setDraggingFromFolder(false);
    const runId = String(e.active.data.current?.runId ?? "");
    const folderId = String(e.over?.data.current?.folderId ?? "");
    if (!runId || !e.over) return;
    const run = source.find((item) => item.id === runId);
    if (!run || (run.folder_id ?? "") === folderId) return;
    try {
      await moveFolder(runId, folderId);
      setCollapsed((current) => ({ ...current, [folderId || "__loose"]: false }));
      const folder = folders.find((item) => item.id === folderId);
      toast(folder ? tr("已移入「{0}」", folder.name) : tr("已移出目录"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("移动失败"), true);
    }
  };

  const createTask = useCallback((folderId = "") => {
    setTab("active");
    setStatusFilter("all");
    setQuery("");
    if (folderId) setCollapsed((current) => ({ ...current, [folderId]: false }));
    openRun("", folderId);
  }, [openRun]);

  const handleToggleFolder = useCallback((folderKey: string) => {
    setCollapsed((c) => ({ ...c, [folderKey]: !c[folderKey] }));
  }, []);

  const handleSelectRun = useCallback((runId: string) => {
    openRun(runId);
    setMobileSidebarOpen(false);
  }, [openRun, setMobileSidebarOpen]);

  const startRename = (kind: "run" | "folder", id: string, value: string) =>
    setRenaming({ kind, id, value });

  const commitRename = async () => {
    if (!renaming) return;
    const name = renaming.value.trim();
    setRenaming(null);
    if (!name) return;
    try {
      if (renaming.kind === "run") {
        await patchRun(renaming.id, { title: name });
        bumpSidebarLists();
      } else {
        await renameFolder(renaming.id, name);
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("重命名失败"), true);
    }
  };

  const runActions = (run: RunMeta): MenuAction[] => [
    {
      key: "rename",
      label: tr("重命名"),
      icon: icons.Pencil,
      hint: "F2",
      onRun: () => startRename("run", run.id, run.title ?? ""),
    },
    {
      key: "auto",
      label: tr("智能命名"),
      icon: icons.Sparkles,
      onRun: async () => {
        try {
          await autoTitle(run.id);
          bumpSidebarLists();
          toast(tr("已生成标题"));
        } catch (err) {
          toast(err instanceof Error ? err.message : tr("智能命名失败"), true);
        }
      },
    },
    {
      key: "pin",
      label: run.is_pinned ? tr("取消置顶") : tr("置顶"),
      icon: icons.Pin,
      onRun: () =>
        patchRun(run.id, { is_pinned: !run.is_pinned })
          .then(bumpSidebarLists)
          .catch(() => toast(tr("操作失败"), true)),
    },
    {
      key: "archive",
      label: run.is_archived ? tr("取消归档") : tr("归档"),
      icon: icons.Archive,
      onRun: async () => {
        try {
          await patchRun(run.id, { is_archived: !run.is_archived });
          await load({ force: true });
          bumpSidebarLists();
          toast(run.is_archived ? tr("已取消归档") : tr("已归档"));
        } catch {
          toast(tr("归档失败"), true);
        }
      },
    },
    {
      key: "pane",
      label: tr("在新分窗打开"),
      icon: icons.Columns2,
      onRun: () => addPane(run.id),
    },
    {
      key: "separate",
      label: tr("独立窗口打开"),
      icon: icons.ExternalLink,
      onRun: () => {
        const target =
          buildSyncedUrl(window.location.href, {
            view: "chat",
            activeRunId: run.id,
            standalone: true,
          }) || `/?standalone=1&run=${encodeURIComponent(run.id)}`;
        window.open(target, "_blank", "noopener");
      },
    },
    {
      key: "copy",
      label: tr("复制运行 ID"),
      icon: icons.Copy,
      onRun: async () => {
        await copyText(run.id);
        toast(tr("已复制运行 ID"));
      },
    },
    {
      key: "delete",
      label: tr("删除会话"),
      icon: icons.Trash2,
      danger: true,
      onRun: async () => {
        const ok = await confirm({
          title: tr("删除这个会话？"),
          text: tr("会话记录与对应沙盒目录会被清理，无法恢复。"),
          okText: tr("删除"),
        });
        if (!ok) return;
        try {
          await removeRun(run.id);
          bumpSidebarLists();
          toast(tr("已删除"));
        } catch (err) {
          toast(err instanceof Error ? err.message : tr("删除失败"), true);
        }
      },
    },
  ];

  const folderActions = (folder: Folder): MenuAction[] => [
    {
      key: "new-task",
      label: tr("新建任务"),
      icon: icons.Plus,
      onRun: () => createTask(folder.id),
    },
    {
      key: "rename",
      label: tr("重命名目录"),
      icon: icons.Pencil,
      onRun: () => startRename("folder", folder.id, folder.name),
    },
    {
      key: "delete",
      label: tr("删除目录"),
      icon: icons.Trash2,
      danger: true,
      onRun: async () => {
        const ok = await confirm({
          title: tr("删除目录「{0}」？", folder.name),
          text: tr("目录内的会话会回到「未分组」，不会删除会话本身。"),
          okText: tr("删除目录"),
        });
        if (!ok) return;
        try {
          await deleteFolder(folder.id);
          toast(tr("已删除目录"));
        } catch (err) {
          toast(err instanceof Error ? err.message : tr("删除目录失败"), true);
        }
      },
    },
  ];

  const runActionsRef = useRef(runActions);
  runActionsRef.current = runActions;
  const folderActionsRef = useRef(folderActions);
  folderActionsRef.current = folderActions;

  const handleRunContext = useCallback((run: RunMeta, e: React.MouseEvent) => {
    setMenu({ x: e.clientX, y: e.clientY, actions: runActionsRef.current(run) });
  }, []);

  const handleFolderContext = useCallback((folder: Folder, e: React.MouseEvent) => {
    setMenu({ x: e.clientX, y: e.clientY, actions: folderActionsRef.current(folder) });
  }, []);

  const submitFolder = async () => {
    const name = folderName.trim();
    setFolderDialog(false);
    setFolderName("");
    if (!name) return;
    try {
      await createFolder(name);
      toast(tr("已创建目录"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("创建目录失败"), true);
    }
  };

  const startResize = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    e.preventDefault();
    cleanupDragRef.current?.();
    const target = e.currentTarget;
    const activePointerId = e.pointerId;
    try {
      target.setPointerCapture(activePointerId);
    } catch {
      /* ignore capture failure */
    }
    const startX = e.clientX;
    const startW = sidebarWidth;
    const shellEl = rootRef.current?.closest<HTMLElement>("[data-app-shell]") ?? null;
    const prevCursor = document.body.style.cursor;
    document.body.style.cursor = "col-resize";
    let latestW = startW;
    let moved = false;
    let rafId: number | null = null;

    const applyCssWidth = () => {
      rafId = null;
      if (shellEl) shellEl.style.setProperty("--sidebar-w", `${latestW}px`);
    };

    const onMove = (ev: PointerEvent) => {
      if (ev.pointerId !== activePointerId) return;
      latestW = Math.min(420, Math.max(208, Math.round(startW + (ev.clientX - startX))));
      moved = true;
      if (shellEl) {
        if (rafId === null) rafId = window.requestAnimationFrame(applyCssWidth);
      } else {
        setSidebarWidth(latestW);
      }
    };

    const cleanup = () => {
      if (cleanupDragRef.current !== cleanup) return;
      cleanupDragRef.current = null;
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", onEnd);
      document.removeEventListener("pointercancel", onEnd);
      target.removeEventListener("lostpointercapture", onLostCapture);
      window.removeEventListener("blur", cleanup);
      try {
        if (target.hasPointerCapture(activePointerId)) {
          target.releasePointerCapture(activePointerId);
        }
      } catch {
        /* ignore release failure */
      }
      document.body.style.cursor = prevCursor;
      if (moved) {
        applyCssWidth();
        setSidebarWidth(latestW);
      }
    };

    const onLostCapture = () => cleanup();

    const onEnd = (ev: PointerEvent) => {
      if (ev.pointerId !== activePointerId) return;
      cleanup();
    };

    cleanupDragRef.current = cleanup;
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerup", onEnd);
    document.addEventListener("pointercancel", onEnd);
    target.addEventListener("lostpointercapture", onLostCapture);
    window.addEventListener("blur", cleanup);
  };

  return (
    <aside
      ref={rootRef}
      aria-label={tr("会话列表")}
      className="relative flex h-full min-h-0 select-none flex-col border-r border-[var(--jh-line)] bg-[var(--jh-sidebar)]"
      style={{ width: mobileSidebarOpen ? "100%" : "var(--sidebar-w)" }}
    >
      <div className="flex flex-col gap-2 px-3 pb-2.5 pt-3">
        <div className="flex h-7 items-center justify-between px-0.5">
          <span className="flex items-center gap-1.5">
            <span className="text-[13px] font-semibold tracking-tight text-[var(--jh-tx-1)]">{tr("会话")}</span>
            <span className="rounded-full bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-[var(--jh-tx-2)]">
              {tab === "active" && statusFilter === "all" && !query.trim()
                ? Math.max(totalActive, filtered.length)
                : filtered.length}
            </span>
          </span>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => createTask()}
              className="inline-flex h-7 items-center gap-1 whitespace-nowrap rounded-[7px] border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] px-2.5 text-[11.5px] font-medium text-[var(--jh-brand)] shadow-[var(--jh-sheen)] transition-colors hover:border-[var(--jh-brand)] hover:bg-[var(--jh-brand-glow)]"
            >
              <Plus size={13} strokeWidth={2} />
              {tr("新建")}
            </button>
            <button
              type="button"
              aria-label={tr("新建目录")}
              title={tr("新建目录")}
              onClick={() => setFolderDialog(true)}
              className="grid h-7 w-7 place-items-center rounded-[7px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
            >
              <FolderPlus size={14} strokeWidth={1.7} />
            </button>
            <IconButton label={tr("收起侧栏 ⌘B")} onClick={() => mobileSidebarOpen ? setMobileSidebarOpen(false) : toggleSidebarAdaptive()}>
              <PanelLeftClose size={14} strokeWidth={1.7} />
            </IconButton>
          </div>
        </div>

        <label className="flex h-8 max-sm:h-9 items-center gap-1.5 rounded-[8px] border border-[var(--jh-line)] bg-[var(--jh-canvas)] px-2 text-[var(--jh-tx-3)] transition-[border-color,box-shadow] focus-within:border-[var(--jh-brand-line)] focus-within:shadow-[0_0_0_3px_var(--jh-brand-soft)]">
          <Search size={14} strokeWidth={1.7} className="shrink-0" />
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={tr("搜索会话 / IP…")}
            aria-label={tr("搜索会话")}
            className="h-auto max-sm:h-auto border-0 bg-transparent p-0 text-[12px] focus:border-0 focus:shadow-none"
          />
          <span className="shrink-0 rounded border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1 py-0.5 font-mono text-[10px] text-[var(--jh-tx-2)]">⌘K</span>
        </label>

        <div role="tablist" aria-label={tr("会话范围")} className="flex gap-0.5 rounded-[8px] border border-[var(--jh-line)] bg-[var(--jh-canvas)] p-0.5">
          {(["active", "archived"] as Tab[]).map((t) => (
            <button
              key={t}
              role="tab"
              aria-selected={tab === t}
              type="button"
              onClick={() => setTab(t)}
              className={`h-6 flex-1 whitespace-nowrap rounded-[6px] text-[11.5px] font-medium transition-colors ${
                tab === t
                  ? "bg-[var(--jh-elevated)] text-[var(--jh-tx-1)] shadow-[var(--jh-sheen)]"
                  : "text-[var(--jh-tx-3)] hover:text-[var(--jh-tx-2)]"
              }`}
            >
              {t === "active" ? tr("活跃") : tr("已归档")}
            </button>
          ))}
        </div>

        <div role="tablist" aria-label={tr("会话状态")} className="flex flex-wrap items-center gap-1">
          {([
            ["all", tr("全部"), 0],
            ["pending", tr("待确认"), statusCounts.pending],
            ["done", tr("已完成"), statusCounts.done],
          ] as const).map(([value, label, count]) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={statusFilter === value}
              onClick={() => setStatusFilter(value)}
              className={`inline-flex h-[24px] items-center gap-1 whitespace-nowrap rounded-[6px] border px-2 text-[10.5px] transition-colors ${
                statusFilter === value
                  ? "border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] font-medium text-[var(--jh-tx-1)] shadow-[var(--jh-sheen)]"
                  : "border-transparent text-[var(--jh-tx-3)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
              }`}
            >
              {label}
              {value === "pending" && count > 0 && <span className="font-mono tabular-nums">({count})</span>}
            </button>
          ))}
        </div>
      </div>

      <DndContext sensors={sensors} onDragStart={onDragStart} onDragCancel={() => setDraggingFromFolder(false)} onDragEnd={onDragEnd}>
        <div className="min-h-0 flex-1 overflow-auto px-2 pb-3">
          {loading && !source.length && <p className="px-2 py-3 text-[11px] text-tx3">{tr("正在读取会话…")}</p>}
          {!loading && !filtered.length && (
            <p className="px-2 py-3 text-[11px] text-tx3">
              {query || statusFilter !== "all" ? tr("没有匹配的会话") : tab === "archived" ? tr("暂无已归档会话") : tr("还没有会话，点上方新建任务")}
            </p>
          )}
          {folders.map((f) => {
            const folderRuns = groups.byFolder.get(f.id) ?? EMPTY_FOLDER_RUNS;
            return (
              <FolderGroup
                key={f.id}
                folderKey={f.id}
                folder={f}
                runs={folderRuns}
                collapsed={Boolean(collapsed[f.id])}
                onToggle={handleToggleFolder}
                activeRunId={activeRunId}
                highlighted={draftFolderId === f.id || folderRuns.some((run) => run.id === activeRunId)}
                onCreateTask={createTask}
                onSelect={handleSelectRun}
                onRunContext={handleRunContext}
                onFolderContext={handleFolderContext}
              />
            );
          })}
          {(groups.loose.length > 0 || draggingFromFolder) && (
            <FolderGroup
              folderKey="__loose"
              folder={null}
              runs={groups.loose}
              collapsed={draggingFromFolder ? false : Boolean(collapsed.__loose)}
              onToggle={handleToggleFolder}
              activeRunId={activeRunId}
              highlighted={groups.loose.some((run) => run.id === activeRunId)}
              onSelect={handleSelectRun}
              onRunContext={handleRunContext}
            />
          )}
          {(hasMoreLocal || hasMoreRemote) && (
            <div className="mt-2 px-1">
              <button
                type="button"
                disabled={loadingMore}
                onClick={() => {
                  if (hasMoreLocal) {
                    setVisibleCount((n) => n + 40);
                  } else if (hasMoreRemote) {
                    setVisibleCount((n) => n + 60);
                    void loadMore();
                  }
                }}
                className="flex h-7 w-full items-center justify-center whitespace-nowrap rounded-[7px] border border-[var(--jh-line)] bg-[var(--jh-elevated)] text-[11px] text-[var(--jh-tx-2)] transition-colors hover:border-[var(--jh-line-strong)] hover:text-[var(--jh-tx-1)] disabled:opacity-50"
              >
                {loadingMore ? tr("加载中…") : tr("加载更多")}
              </button>
            </div>
          )}
        </div>
      </DndContext>

      {!mobileSidebarOpen && (
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label={tr("调整会话栏宽度")}
        onPointerDown={startResize}
        className="absolute -right-1 top-0 h-full w-2 cursor-col-resize"
      />
      )}

      {menu && <ContextMenu x={menu.x} y={menu.y} actions={menu.actions.filter((action) => !mobileSidebarOpen || action.key !== "pane")} onClose={() => setMenu(null)} />}

      <Dialog
        open={Boolean(renaming)}
        onClose={() => setRenaming(null)}
        title={renaming?.kind === "folder" ? tr("重命名目录") : tr("重命名会话")}
        footer={
          <>
            <Button size="sm" variant="outline" onClick={() => setRenaming(null)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={commitRename}>
              {tr("保存")}
            </Button>
          </>
        }
      >
        <Input
          autoFocus
          value={renaming?.value ?? ""}
          onChange={(e) => setRenaming((r) => (r ? { ...r, value: e.target.value } : r))}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Enter") commitRename();
          }}
          className="mt-2"
        />
      </Dialog>

      <Dialog
        open={folderDialog}
        onClose={() => setFolderDialog(false)}
        title={tr("新建目录")}
        description={tr("目录用于归类会话，可拖拽移动。")}
        footer={
          <>
            <Button size="sm" variant="outline" onClick={() => setFolderDialog(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={submitFolder}>
              {tr("创建")}
            </Button>
          </>
        }
      >
        <Input
          autoFocus
          value={folderName}
          placeholder={tr("目录名称")}
          onChange={(e) => setFolderName(e.target.value)}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Enter") submitFolder();
          }}
          className="mt-2"
        />
      </Dialog>

      {confirmNode}
    </aside>
  );
}

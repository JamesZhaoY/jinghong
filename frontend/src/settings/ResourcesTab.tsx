import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  ChevronRight,
  Clock,
  Eye,
  History,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { Button, Pill } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/Dialog";
import { cn } from "@/components/ui/cn";
import { ApiError } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useSystemStatusStore } from "@/stores/systemStatus";
import { useUi } from "@/stores/ui";
import {
  loadResourceHistory,
  loadResourceLeaks,
  reclaimResources,
  type ResourceLeakCategoryKey,
  type ResourceLeakReport,
  type ResourceReclaimHistoryItem,
  type ResourceReclaimResult,
} from "./settingsApi";

export function computePreviewRemainingSec(
  expiresAt: number | undefined,
  serverNow: number | undefined,
  nowMs: number,
  clientReceivedAtMs: number,
): number {
  if (!expiresAt || !Number.isFinite(expiresAt) || expiresAt <= 0) return 0;
  // Use server_now anchor when available to eliminate host/browser clock skew.
  const baseServerSec =
    typeof serverNow === "number" && Number.isFinite(serverNow) && serverNow > 0
      ? serverNow + Math.max(0, nowMs - clientReceivedAtMs) / 1000
      : nowMs / 1000;
  return Math.max(0, Math.ceil(expiresAt - baseServerSec));
}

function fmtCountdown(sec: number): string {
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return m > 0 ? `${m}:${String(s).padStart(2, "0")}` : `${s}s`;
}

function PreviewCountdown({
  expiresAt,
  serverNow,
  receivedAtMs,
  onExpiredChange,
}: {
  expiresAt?: number;
  serverNow?: number;
  receivedAtMs: number;
  onExpiredChange: (expired: boolean) => void;
}) {
  const [remaining, setRemaining] = useState(() =>
    computePreviewRemainingSec(expiresAt, serverNow, Date.now(), receivedAtMs),
  );

  useEffect(() => {
    const sync = () => {
      const next = computePreviewRemainingSec(expiresAt, serverNow, Date.now(), receivedAtMs);
      setRemaining(next);
      onExpiredChange(next <= 0);
    };
    sync();
    const id = window.setInterval(sync, 1000);
    return () => window.clearInterval(id);
  }, [expiresAt, serverNow, receivedAtMs, onExpiredChange]);

  if (!expiresAt) return null;
  if (remaining <= 0) {
    return (
      <span className="inline-flex items-center gap-1 rounded-md border border-danger/35 bg-danger/10 px-2 py-0.5 font-mono text-[10.5px] font-medium text-danger">
        <Clock size={11} strokeWidth={1.8} />
        {bilingual("快照已过期", "Snapshot expired")}
      </span>
    );
  }
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono text-[10.5px] tabular-nums",
        remaining <= 20
          ? "border-amber/40 bg-amber/10 text-amber"
          : "border-line bg-bg/60 text-tx2",
      )}
    >
      <Clock size={11} strokeWidth={1.8} />
      {bilingual("快照有效 ", "Valid ")}
      {fmtCountdown(remaining)}
    </span>
  );
}

const CATEGORY_LABELS: Record<ResourceLeakCategoryKey, { label: () => string; hint: () => string; action: () => string }> = {
  subprocesses: {
    label: () => tr("超时子进程"),
    hint: () => tr("Python / 源码执行 / REA"),
    action: () => tr("终止"),
  },
  browser_sessions: {
    label: () => tr("孤立浏览器 / VNC"),
    hint: () => tr("已结束任务仍持有的会话"),
    action: () => tr("关闭"),
  },
  proxy_slots: {
    label: () => tr("未释放代理槽位"),
    hint: () => tr("已结束或长期空闲槽位"),
    action: () => tr("释放"),
  },
  http_pools: {
    label: () => tr("空闲 HTTP 连接池"),
    hint: () => tr("宿主机 / 网关 / 沙盒连接池"),
    action: () => tr("清理"),
  },
  remote_approvals: {
    label: () => tr("过期远程审批"),
    hint: () => tr("已过期或已消费审批令牌"),
    action: () => tr("清理"),
  },
  stalled_runs: {
    label: () => tr("无事件运行任务"),
    hint: () => tr("长时间无事件的运行中会话"),
    action: () => tr("停止"),
  },
  runtime_caches: {
    label: () => bilingual("旧运行时缓存", "Stale runtime caches"),
    hint: () => bilingual("升级后残留的旧版 Chrome / Camoucat / REA", "Inactive Chrome / Camoucat / REA installs"),
    action: () => tr("清理"),
  },
};

const CATEGORY_ORDER: ResourceLeakCategoryKey[] = [
  "subprocesses",
  "browser_sessions",
  "proxy_slots",
  "http_pools",
  "remote_approvals",
  "stalled_runs",
  "runtime_caches",
];

function formatPreviewItem(catKey: ResourceLeakCategoryKey, it: Record<string, unknown>) {
  if (catKey === "subprocesses") {
    const id = it.exec_id ? `${it.kind}:${it.exec_id}` : `${it.kind} PID ${it.pid ?? "?"}`;
    const owner = it.run_id ? String(it.run_id) : "—";
    return { title: id, owner, detail: `${it.reason ?? ""} · ${it.age_sec ?? 0}s` };
  }
  if (catKey === "browser_sessions") {
    const title = `${it.engine ?? "browser"} · ${it.session_key ?? ""}`;
    const owner = it.run_id ? `${it.run_id} (${it.run_status ?? ""})` : String(it.run_status ?? "—");
    const vnc = it.vnc_port ? `VNC:${it.vnc_port}` : "";
    return { title, owner, detail: [vnc, `${it.idle_sec ?? 0}s`, String(it.reason ?? "")].filter(Boolean).join(" · ") };
  }
  if (catKey === "proxy_slots") {
    const title = `Slot #${it.slot_id ?? "?"} (${it.mode ?? ""})`;
    const owner = it.run_id ? `${it.run_id} (${it.run_status ?? ""})` : String(it.owner_exec_id || it.run_status || "—");
    return { title, owner, detail: [`${it.age_sec ?? 0}s`, String(it.reason ?? "")].filter(Boolean).join(" · ") };
  }
  if (catKey === "http_pools") {
    return {
      title: String(it.pool ?? "http_pool"),
      owner: tr("连接池"),
      detail: tr(
        "空闲过期 {0} · 待关闭 {1} · 泄漏 {2}",
        Number(it.idle_stale ?? 0),
        Number(it.pending_close ?? 0),
        Number(it.closed_loop_leaks ?? 0),
      ),
    };
  }
  if (catKey === "remote_approvals") {
    return {
      title: `${it.event ?? "token"} (${it.token_prefix ?? ""}…)`,
      owner: String(it.run_id ?? "—"),
      detail: String(it.reason ?? "expired"),
    };
  }
  if (catKey === "runtime_caches") {
    const sizeBytes = Number(it.size_bytes ?? 0);
    const sizeMb = sizeBytes > 0 ? `${(sizeBytes / (1024 * 1024)).toFixed(1)} MB` : "0 MB";
    return {
      title: `${String(it.runtime ?? "runtime")} · ${String(it.name ?? "")}`,
      owner: bilingual("旧版本目录", "Inactive version"),
      detail: sizeMb,
    };
  }
  return {
    title: String(it.title || it.run_id || ""),
    owner: String(it.run_id ?? "—"),
    detail: `${it.reason ?? ""} · ${it.silent_sec ?? 0}s`,
  };
}

export function ResourcesTab() {
  const [resourceReport, setResourceReport] = useState<ResourceLeakReport | null>(null);
  const [history, setHistory] = useState<ResourceReclaimHistoryItem[]>([]);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [expandedHistory, setExpandedHistory] = useState<Record<number, boolean>>({});
  const [resourceBusy, setResourceBusy] = useState("");
  const [previewExpired, setPreviewExpired] = useState(false);
  const [reclaimPreview, setReclaimPreview] = useState<{
    target: "all" | ResourceLeakCategoryKey;
    label: string;
    result: ResourceReclaimResult;
    receivedAtMs: number;
  } | null>(null);
  const autoPreviewSeq = useUi((s) => s.resourceAutoPreviewSeq);
  const consumeResourceAutoPreview = useUi((s) => s.consumeResourceAutoPreview);

  const loadHistory = useCallback(async () => {
    setHistoryLoading(true);
    try {
      const res = await loadResourceHistory(20);
      setHistory(Array.isArray(res?.items) ? res.items : []);
    } catch {
      /* keep prior list */
    } finally {
      setHistoryLoading(false);
    }
  }, []);

  const loadInitial = useCallback(async () => {
    const [rep] = await Promise.all([
      loadResourceLeaks(false).catch(() => null),
      loadHistory(),
    ]);
    if (rep) setResourceReport(rep);
  }, [loadHistory]);

  useEffect(() => {
    void loadInitial();
  }, [loadInitial]);

  const doOpenReclaimPreview = useCallback(
    async (target: "all" | ResourceLeakCategoryKey, label: string) => {
      setResourceBusy(`preview:${target}`);
      setPreviewExpired(false);
      try {
        const preview = await reclaimResources([target], true);
        if (preview.report) setResourceReport(preview.report);
        setReclaimPreview({ target, label, result: preview, receivedAtMs: Date.now() });
      } catch (err) {
        toast(err instanceof Error ? err.message : tr("获取回收预览失败"), true);
      } finally {
        setResourceBusy("");
      }
    },
    [],
  );

  useEffect(() => {
    if (autoPreviewSeq > 0) {
      consumeResourceAutoPreview(autoPreviewSeq);
      void doOpenReclaimPreview("all", tr("全部资源"));
    }
  }, [autoPreviewSeq, consumeResourceAutoPreview, doOpenReclaimPreview]);

  async function doRefreshResources() {
    setResourceBusy("inspect");
    try {
      const report = await loadResourceLeaks(true);
      setResourceReport(report);
      void useSystemStatusStore.getState().refreshStatus();
      toast(
        report.total_leaks > 0
          ? tr("巡检完成：发现 {0} 项可回收资源", report.total_leaks)
          : tr("巡检完成：未发现资源泄漏"),
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("资源巡检失败"), true);
    } finally {
      setResourceBusy("");
    }
  }

  async function doConfirmReclaim() {
    if (!reclaimPreview) return;
    const { target, label, result: previewResult } = reclaimPreview;
    const previewId = previewResult.preview_id ?? "";
    setResourceBusy(`reclaim:${target}`);
    try {
      const res = await reclaimResources([target], false, previewId);
      if (res.report) setResourceReport(res.report);
      setReclaimPreview(null);
      setPreviewExpired(false);
      void useSystemStatusStore.getState().refreshStatus();
      void loadHistory();
      const skippedCount = Object.values(res.skipped_state_changed ?? {}).reduce(
        (acc, arr) => acc + (Array.isArray(arr) ? arr.length : 0),
        0,
      );
      if (res.errors?.length) {
        toast(tr("回收完成，但存在 {0} 项警告：{1}", res.errors.length, res.errors[0]), true);
      } else if (skippedCount > 0) {
        toast(
          tr(
            "回收完成（已跳过 {0} 项状态变更资源，剩余 {1} 项待处理）",
            skippedCount,
            res.report?.total_leaks ?? 0,
          ),
        );
      } else {
        toast(
          res.report?.total_leaks
            ? tr("已执行回收，当前剩余 {0} 项待处理", res.report.total_leaks)
            : tr("资源回收完成，当前无泄漏项"),
        );
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        toast(tr("回收预览已过期，已自动刷新最新清单"), true);
        try {
          const fresh = await reclaimResources([target], true);
          if (fresh.report) setResourceReport(fresh.report);
          setPreviewExpired(false);
          setReclaimPreview({ target, label, result: fresh, receivedAtMs: Date.now() });
        } catch {
          setReclaimPreview(null);
        }
      } else {
        toast(err instanceof Error ? err.message : tr("资源回收失败"), true);
      }
    } finally {
      setResourceBusy("");
    }
  }

  return (
    <div className="flex flex-col gap-3">
      {/* 实时资源巡检与回收 */}
      <section className="jh-surface flex flex-col gap-2.5 rounded-[11px] px-3.5 py-3">
        <header className="flex flex-wrap items-center gap-2">
          <div className="flex flex-1 items-center gap-2">
            <Activity size={14} strokeWidth={1.8} className="text-accent" />
            <h3 className="text-[12.5px] font-semibold">{tr("资源泄漏巡检与回收")}</h3>
          </div>
          {!resourceReport || !resourceReport.checked_at ? (
            <Pill tone="idle">{tr("未巡检")}</Pill>
          ) : resourceReport.unavailable_probes?.length ? (
            <Pill tone="err">{tr("探针异常")}</Pill>
          ) : resourceReport.total_leaks > 0 ? (
            <Pill tone="warn">{tr("发现 {0} 项泄漏", resourceReport.total_leaks)}</Pill>
          ) : (
            <Pill tone="ok">{tr("健康")}</Pill>
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={() => void doRefreshResources()}
            disabled={Boolean(resourceBusy)}
          >
            <RefreshCw
              size={12}
              strokeWidth={1.7}
              className={resourceBusy === "inspect" ? "animate-spin" : undefined}
            />
            {tr("立即巡检")}
          </Button>
          <Button
            size="sm"
            variant={resourceReport && resourceReport.total_leaks > 0 ? "danger" : "outline"}
            onClick={() => void doOpenReclaimPreview("all", tr("全部资源"))}
            disabled={Boolean(resourceBusy) || !resourceReport || resourceReport.total_leaks <= 0}
          >
            <Eye size={12} strokeWidth={1.7} />
            {resourceBusy === "preview:all" ? tr("生成预览…") : tr("预览并回收")}
          </Button>
        </header>
        <p className="text-[10.5px] leading-relaxed text-tx3">
          {tr("后台每 5 分钟自动巡检浏览器、VNC、代理槽位、HTTP 连接池、子进程与运行任务，巡检结果同步写入健康接口和审计日志。")}
          {resourceReport?.checked_at ? (
            <span className="ml-1.5 font-mono text-[10px]">
              · {tr("上次巡检：{0}", fmtRelative(resourceReport.checked_at))}
              {resourceReport.last_reclaim_at
                ? ` · ${tr("上次回收：{0}", fmtRelative(resourceReport.last_reclaim_at))}`
                : ""}
            </span>
          ) : null}
        </p>

        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {CATEGORY_ORDER.map((key) => {
            const meta = CATEGORY_LABELS[key];
            const label = meta.label();
            const hint = meta.hint();
            const cat = resourceReport?.categories?.[key];
            const available = cat ? cat.available !== false : true;
            const leaked = Number(cat?.leaked_count ?? 0);
            const total = Number(cat?.total_count ?? 0);
            const isReclaiming = resourceBusy === `reclaim:${key}`;
            return (
              <div
                key={key}
                className={cn(
                  "flex flex-col gap-1.5 rounded-lg border px-2.5 py-2",
                  !available
                    ? "border-danger/30 bg-danger/5"
                    : leaked > 0
                      ? "border-amber/35 bg-amber/6"
                      : "border-line bg-bg/50",
                )}
              >
                <div className="flex items-center justify-between gap-1.5">
                  <span className="truncate text-[11px] font-medium text-tx">{label}</span>
                  {!available ? (
                    <Pill tone="err">{tr("不可达")}</Pill>
                  ) : leaked > 0 ? (
                    <Pill tone="warn">{tr("{0} 项异常", leaked)}</Pill>
                  ) : (
                    <Pill tone="ok">{tr("正常")}</Pill>
                  )}
                </div>
                <p className="text-[10px] text-tx3">
                  {hint}
                  {available ? (
                    <span className="ml-1 font-mono tabular-nums">({tr("总数 {0}", total)})</span>
                  ) : null}
                </p>
                {!available && cat?.error ? (
                  <p className="truncate text-[9.5px] text-danger" title={cat.error}>
                    {cat.error}
                  </p>
                ) : null}
                <div className="mt-auto flex items-center justify-end pt-1">
                  <Button
                    size="sm"
                    variant={leaked > 0 ? "danger" : "outline"}
                    onClick={() => void doOpenReclaimPreview(key, label)}
                    disabled={Boolean(resourceBusy) || leaked <= 0}
                  >
                    <Trash2 size={11} strokeWidth={1.7} />
                    {isReclaiming
                      ? tr("回收中…")
                      : resourceBusy === `preview:${key}`
                        ? tr("预览中…")
                        : tr("回收")}
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {/* 近期回收历史（来自 audit_logs 脱敏摘要） */}
      <section className="jh-surface flex flex-col gap-2 rounded-[11px] px-3.5 py-3">
        <header className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <History size={13} strokeWidth={1.8} className="text-tx2" />
            <h3 className="text-[12px] font-semibold">
              {bilingual("近期回收历史", "Recent Reclaim History")}
            </h3>
            {history.length > 0 && (
              <span className="font-mono text-[10px] text-tx3">({history.length})</span>
            )}
          </div>
          <Button size="sm" variant="outline" onClick={() => void loadHistory()} disabled={historyLoading}>
            <RefreshCw size={11} strokeWidth={1.7} className={historyLoading ? "animate-spin" : undefined} />
            {tr("刷新")}
          </Button>
        </header>

        {historyLoading && history.length === 0 ? (
          <p className="py-3 text-center text-[11px] text-tx3">{bilingual("正在读取回收记录…", "Loading reclaim history…")}</p>
        ) : history.length === 0 ? (
          <p className="rounded-lg border border-line bg-bg/50 px-3 py-4 text-center text-[11px] text-tx3">
            {bilingual("暂无资源回收操作记录。", "No reclaim operations recorded yet.")}
          </p>
        ) : (
          <div className="flex flex-col gap-1.5">
            {history.map((item) => {
              const isOpen = Boolean(expandedHistory[item.id]);
              const targetSummary =
                item.targets.length >= CATEGORY_ORDER.length || item.targets.includes("all")
                  ? tr("全部资源")
                  : item.targets
                      .map((k) => CATEGORY_LABELS[k as ResourceLeakCategoryKey]?.label() ?? k)
                      .join(" / ") || tr("全部资源");
              return (
                <div key={item.id} className="overflow-hidden rounded-lg border border-line bg-bg/50">
                  <button
                    type="button"
                    aria-expanded={isOpen}
                    onClick={() => setExpandedHistory((prev) => ({ ...prev, [item.id]: !isOpen }))}
                    className="flex w-full flex-wrap items-center gap-2 px-2.5 py-2 text-left text-[11px] transition-colors hover:bg-[var(--jh-hover)]"
                  >
                    <ChevronRight
                      size={12}
                      strokeWidth={1.8}
                      className={cn("shrink-0 text-tx3 transition-transform duration-150", isOpen && "rotate-90")}
                    />
                    <span className="font-mono text-[10.5px] text-tx3">
                      {item.ts > 0 ? fmtRelative(item.ts) : "—"}
                    </span>
                    <span className="min-w-0 flex-1 truncate font-medium text-tx">{targetSummary}</span>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Pill tone="ok">{bilingual(`回收 ${item.reclaimed_total}`, `Reclaimed ${item.reclaimed_total}`)}</Pill>
                      {item.skipped_total > 0 && (
                        <Pill tone="idle">{bilingual(`跳过 ${item.skipped_total}`, `Skipped ${item.skipped_total}`)}</Pill>
                      )}
                      {item.error_count > 0 && (
                        <Pill tone="err">{bilingual(`${item.error_count} 项警告`, `${item.error_count} warnings`)}</Pill>
                      )}
                    </div>
                  </button>
                  {isOpen && (
                    <div className="flex flex-col gap-1.5 border-t border-line/70 px-3 py-2 text-[10.5px] text-tx2">
                      <div className="flex flex-wrap gap-2 font-mono text-[10px] text-tx3">
                        {item.preview_id && <span>snapshot: {item.preview_id.slice(0, 14)}</span>}
                        <span>{bilingual(`剩余泄漏：${item.remaining_leaks}`, `Remaining leaks: ${item.remaining_leaks}`)}</span>
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {Object.entries(item.reclaimed_counts).map(([cat, cnt]) => (
                          <span
                            key={cat}
                            className="rounded border border-line bg-panel px-1.5 py-0.5 text-[10px] text-tx2"
                          >
                            {CATEGORY_LABELS[cat as ResourceLeakCategoryKey]?.label() ?? cat}:{" "}
                            <strong className="font-mono text-tx">{cnt}</strong>
                            {item.skipped_counts[cat] ? (
                              <span className="ml-1 text-tx3">
                                ({bilingual(`跳过 ${item.skipped_counts[cat]}`, `skipped ${item.skipped_counts[cat]}`)})
                              </span>
                            ) : null}
                          </span>
                        ))}
                      </div>
                      {item.errors.length > 0 && (
                        <ul className="list-disc space-y-0.5 pl-4 text-[10px] text-danger">
                          {item.errors.map((err, idx) => (
                            <li key={idx}>{err}</li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 回收预览对话框（含独立倒计时组件） */}
      {reclaimPreview && (() => {
        const previewGroups = (reclaimPreview.result.targets as ResourceLeakCategoryKey[])
          .map((catKey) => {
            const entry = (reclaimPreview.result.reclaimed?.[catKey] ?? {}) as {
              would_reclaim?: number;
              snapshot_mode?: string;
              items?: Array<Record<string, unknown>>;
            };
            const meta = CATEGORY_LABELS[catKey];
            return {
              key: catKey,
              label: meta ? meta.label() : catKey,
              action: meta ? meta.action() : tr("回收"),
              snapshotMode: entry.snapshot_mode === "threshold" ? "threshold" : "exact",
              count: Number(entry.would_reclaim ?? 0),
              items: Array.isArray(entry.items) ? entry.items : [],
            };
          })
          .filter((g) => g.count > 0 || g.items.length > 0);
        const totalWouldReclaim = previewGroups.reduce((sum, g) => sum + g.count, 0);
        const executing = resourceBusy.startsWith("reclaim:");
        const refreshingPreview = resourceBusy.startsWith("preview:");
        return (
          <Dialog
            open
            width={640}
            title={
              reclaimPreview.target === "all"
                ? tr("资源回收预览（全部异常项）")
                : tr("资源回收预览 · {0}", reclaimPreview.label)
            }
            description={bilingual(
              "以下清单已绑定快照，确认执行仅处理清单中仍满足条件的资源，不会误操作新出现的异常，已恢复活跃的资源会自动跳过。",
              "Snapshot-bound preview: confirmation only acts on listed items that still meet reclaim criteria; recovered active items are skipped automatically.",
            )}
            onClose={() => {
              if (!executing) setReclaimPreview(null);
            }}
            footer={
              <div className="flex w-full flex-wrap items-center justify-between gap-2">
                <PreviewCountdown
                  expiresAt={reclaimPreview.result.expires_at}
                  serverNow={reclaimPreview.result.server_now}
                  receivedAtMs={reclaimPreview.receivedAtMs}
                  onExpiredChange={setPreviewExpired}
                />
                <div className="flex items-center gap-2">
                  <Button onClick={() => setReclaimPreview(null)} disabled={executing}>
                    {tr("取消")}
                  </Button>
                  {previewExpired ? (
                    <Button
                      variant="primary"
                      disabled={refreshingPreview}
                      onClick={() => void doOpenReclaimPreview(reclaimPreview.target, reclaimPreview.label)}
                    >
                      <RefreshCw size={12} strokeWidth={1.7} className={refreshingPreview ? "animate-spin" : undefined} />
                      {bilingual("快照已过期 · 重新生成预览", "Expired · Refresh preview")}
                    </Button>
                  ) : (
                    <Button
                      variant="danger"
                      disabled={executing || totalWouldReclaim <= 0}
                      onClick={() => void doConfirmReclaim()}
                    >
                      <Trash2 size={12} strokeWidth={1.7} />
                      {executing ? tr("回收中…") : tr("确认执行回收 ({0})", totalWouldReclaim)}
                    </Button>
                  )}
                </div>
              </div>
            }
          >
            {previewGroups.length === 0 ? (
              <p className="rounded-lg border border-line bg-bg/60 px-3 py-4 text-center text-[12px] text-tx2">
                {tr("当前预检未发现可回收的异常资源，无需执行回收。")}
              </p>
            ) : (
              <div className="flex max-h-[55vh] flex-col gap-2.5 overflow-auto pr-0.5 text-[11.5px]">
                {previewGroups.map((group) => (
                  <div key={group.key} className="rounded-lg border border-line bg-bg/50 p-2.5">
                    <div className="mb-1.5 flex items-center justify-between gap-2">
                      <span className="font-semibold text-tx">{group.label}</span>
                      <div className="flex items-center gap-1.5">
                        {group.snapshotMode === "threshold" && (
                          <Pill tone="idle">{tr("按当前阈值清理")}</Pill>
                        )}
                        <Pill tone="warn">{tr("{0} 项待{1}", group.count, group.action)}</Pill>
                      </div>
                    </div>
                    {group.items.length > 0 ? (
                      <div className="flex flex-col gap-1">
                        {group.items.slice(0, 20).map((it, idx) => {
                          const row = formatPreviewItem(group.key, it);
                          return (
                            <div
                              key={`${group.key}-${idx}`}
                              className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 rounded border border-line/60 bg-panel/70 px-2 py-1"
                            >
                              <span className="min-w-0 truncate font-mono text-[10.5px] text-tx" title={row.title}>
                                {row.title}
                              </span>
                              <span className="text-[10px] text-tx2">{row.owner}</span>
                              <span className="w-full truncate font-mono text-[9.5px] text-tx3" title={row.detail}>
                                {row.detail}
                              </span>
                            </div>
                          );
                        })}
                        {group.items.length > 20 && (
                          <p className="text-[10px] text-tx3">
                            {tr("其余 {0} 项未展开…", group.items.length - 20)}
                          </p>
                        )}
                      </div>
                    ) : (
                      <p className="text-[10.5px] text-tx3">
                        {tr("将清理 {0} 项过期状态记录。", group.count)}
                      </p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </Dialog>
        );
      })()}
    </div>
  );
}

import { tr } from "@/i18n";
import { Attention } from "./Attention";
import { SiteArchive } from "./SiteArchive";
import { bilingual as t, useLocaleKey } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  Plus,
  CheckCircle2,
  ChevronRight,
  Clock,
  Gauge,
  KeyRound,
  RefreshCw,
  FileText,
  Code2,
  Terminal,
} from "lucide-react";
import { Button, EmptyState, Panel, Pill } from "@/components/ui/primitives";
import { get, listOf } from "@/lib/api";
import { useRuns } from "@/stores/runs";
import { prepareTask } from "@/stores/taskOptions";
import { useUi } from "@/stores/ui";
import { useTopbarSlot } from "@/shell/topbarSlot";
import { fmtRelative } from "@/lib/format";
import type { OverviewCounts, Prompt, RunMeta, SourceScript } from "@/lib/types";
import { loadOverview, loadPending, loadSystemStatus, type RuntimeLights } from "./homeApi";

interface DiagSummary {
  days: number;
  total_calls: number;
  ok_calls: number;
  error_calls: number;
  error_rate: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_hit_rate: number;
  total_cost_usd: number;
  avg_duration_ms: number;
  avg_first_token_ms: number;
  by_model: Array<{
    provider: string;
    model: string;
    protocol?: string;
    calls: number;
    error_rate: number;
    cache_hit_rate: number;
    cost_usd: number;
    avg_first_token_ms: number;
  }>;
}

interface LoadedState {
  overview: OverviewCounts | null;
  pending: Prompt[];
  pendingTotal: number;
  recentRuns: RunMeta[];
  scheduledSources: SourceScript[];
  scheduledTotal: number;
  diagSummary: DiagSummary | null;
  lights: RuntimeLights | null;
  version: string;
  mode: string;
  providers: number;
  proxies: number;
  mailboxes: number;
  fetchedAt: number;
}

const EMPTY: LoadedState = {
  overview: null,
  pending: [],
  pendingTotal: 0,
  recentRuns: [],
  scheduledSources: [],
  scheduledTotal: 0,
  diagSummary: null,
  lights: null,
  version: "",
  mode: "",
  providers: 0,
  proxies: 0,
  mailboxes: 0,
  fetchedAt: 0,
};

function MetricCard({
  label,
  value,
  note,
  tone,
  onClick,
}: {
  label: string;
  value: string;
  note?: string;
  tone?: "amber" | "accent";
  onClick?: () => void;
}) {
  const color = tone === "amber" ? "text-amber" : tone === "accent" ? "text-accent" : "text-tx";
  const cls = "jh-surface group rounded-[11px] px-3.5 py-3 text-left transition-[border-color,transform] duration-150 hover:-translate-y-px hover:border-[var(--jh-line-strong)]";
  if (onClick) {
    return (
      <button type="button" onClick={onClick} className={cls}>
        <div className="whitespace-nowrap text-[10.5px] text-tx3">{label}</div>
        <div className={`mt-1.5 font-mono text-[20px] leading-none font-semibold tracking-tight tabular-nums ${color}`}>{value}</div>
        {note && <div className="mt-1.5 text-[10px] leading-snug text-tx3">{note}</div>}
      </button>
    );
  }
  return (
    <div className={cls}>
      <div className="whitespace-nowrap text-[10.5px] text-tx3">{label}</div>
      <div className={`mt-1.5 font-mono text-[20px] leading-none font-semibold tracking-tight tabular-nums ${color}`}>{value}</div>
      {note && <div className="mt-1.5 text-[10px] leading-snug text-tx3">{note}</div>}
    </div>
  );
}

function StatCard({
  label,
  value,
  note,
  icon: Icon,
  iconClass,
  iconBg,
  highlight,
  onClick,
}: {
  label: string;
  value?: number;
  note: string;
  icon: typeof KeyRound;
  iconClass?: string;
  iconBg?: string;
  highlight?: boolean;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`jh-surface group relative overflow-hidden rounded-[11px] p-3.5 text-left transition-[border-color,transform,box-shadow] duration-150 hover:-translate-y-px hover:border-[var(--jh-line-strong)] ${
        highlight ? "border-[var(--jh-amber-line)]" : ""
      }`}
    >
      {highlight && (
        <span aria-hidden className="pointer-events-none absolute inset-x-0 top-0 h-[2px] bg-[var(--jh-amber)]/75" />
      )}
      <div className="flex items-center justify-between gap-2">
        <span className="whitespace-nowrap text-[11px] font-medium text-tx2">{label}</span>
        <span className={`grid h-6 w-6 shrink-0 place-items-center rounded-[7px] ${iconBg ?? "bg-[var(--jh-subtle)]"}`}>
          <Icon size={13.5} strokeWidth={1.8} className={iconClass ?? "text-tx3"} />
        </span>
      </div>
      <div className="mt-2 font-mono text-[24px] leading-none font-semibold tracking-tight tabular-nums text-tx">
        {value === undefined ? "—" : value}
      </div>
      <div className="mt-2 flex items-center justify-between gap-2 text-[10px] leading-snug text-tx3">
        <span className="truncate">{note}</span>
        <ArrowUpRight
          size={12}
          strokeWidth={1.8}
          className="shrink-0 opacity-0 transition-all duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-accent group-hover:opacity-100"
        />
      </div>
    </button>
  );
}

function HealthRow({ ok, name, detail }: { ok: boolean; name: string; detail: string }) {
  return (
    <div className="flex items-center gap-2 py-1 text-[10.5px]">
      <i
        aria-hidden
        className={`h-1.5 w-1.5 flex-none rounded-full ${ok ? "bg-teal" : "bg-amber"}`}
      />
      <b className="flex-1 font-medium text-tx2">{name}</b>
      <span className="text-[10px] text-tx3">{detail}</span>
    </div>
  );
}

function PendingRow({ item, onOpen }: { item: Prompt; onOpen: () => void }) {
  const tone = item.kind === "credential" ? "idle" : item.kind === "source_code" ? "accent" : "warn";
  const label = item.kind === "credential" ? tr("凭据") : item.kind === "source_code" ? tr("源码") : tr("文档");
  const subtitle = [item.agent_label || "Agent", item.summary].filter(Boolean).join(" · ");
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group flex w-full items-center gap-2.5 rounded-md border-b border-line px-1.5 py-2.5 text-left last:border-0 hover:bg-accent/8"
    >
      <Pill tone={tone} className="flex-none">{label}</Pill>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-[11.5px] font-medium text-tx">{item.title || item.site || tr("未命名提案")}</span>
        <span className="mt-0.5 block truncate text-[10px] text-tx3">
          {subtitle ? `${subtitle} · ` : ""}{fmtRelative(item.created_at)}
        </span>
      </span>
      <span aria-hidden="true" className="flex-none text-[11px] text-tx3 transition-colors group-hover:text-accent">→</span>
    </button>
  );
}

function HomeQuickLauncher({ disabled }: { disabled?: boolean }) {
  const [prompt, setPrompt] = useState("");
  const [engine, setEngine] = useState<"" | "chrome" | "firefox">("");

  const presets = [
    t("逆向目标站登录接口签名并完成 10 组重算验证", "Reverse target login signature and verify 10 samples"),
    t("使用未占用本地邮箱完成注册与邮件验证链路", "Run registration and mail verification with an unused local mailbox"),
    t("巡检代理槽位连通性与出口指纹一致性", "Probe proxy slot connectivity and browser fingerprint consistency"),
  ];

  const launch = (text?: string) => {
    const clean = (text ?? prompt).trim();
    if (!clean) return;
    prepareTask({
      prompt: clean,
      ...(engine ? { browser_engine: engine } : {}),
    });
    setPrompt("");
  };

  const hasPrompt = Boolean(prompt.trim());

  return (
    <div
      data-home-quick-launch
      className="jh-surface-raised relative overflow-hidden rounded-[12px] p-3.5"
    >
      <div
        aria-hidden
        className="pointer-events-none absolute inset-x-0 top-0 h-24 opacity-80"
        style={{ background: "radial-gradient(ellipse 52% 90% at 32% 0%, var(--jh-brand-glow), transparent 100%)" }}
      />
      <div className="relative z-10 flex flex-wrap items-center gap-2">
        <div className="flex h-9 min-w-[200px] flex-1 items-center gap-2 rounded-[8px] border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)] px-2.5 transition-[border-color,box-shadow] focus-within:border-[var(--jh-brand-line)] focus-within:shadow-[0_0_0_3px_var(--jh-brand-soft)]">
          <Terminal size={13.5} strokeWidth={1.8} className="shrink-0 text-[var(--jh-brand)]" aria-hidden="true" />
          <input
            type="text"
            value={prompt}
            disabled={disabled}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                e.preventDefault();
                launch();
              }
            }}
            placeholder={t(
              "输入任务目标后回车，带入工作台执行…",
              "Describe a goal and press Enter…",
            )}
            aria-label={t("快捷发起任务", "Quick start task")}
            className="h-full min-w-0 flex-1 bg-transparent text-[12.5px] text-tx outline-none placeholder:text-tx3"
          />
          {hasPrompt && (
            <kbd className="hidden shrink-0 rounded border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[9.5px] text-tx3 sm:inline">
              ↵
            </kbd>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 max-sm:w-full max-sm:justify-between">
          <div
            role="group"
            aria-label={t("浏览器引擎", "Browser engine")}
            className="inline-flex h-9 flex-none items-center rounded-[8px] border border-[var(--jh-line)] bg-[var(--jh-sidebar)] p-0.5 text-[11px]"
          >
            {(
              [
                ["", t("默认引擎", "Default")],
                ["chrome", "Chrome"],
                ["firefox", "Firefox"],
              ] as const
            ).map(([val, label]) => (
              <button
                key={val || "default"}
                type="button"
                onClick={() => setEngine(val)}
                aria-pressed={engine === val}
                className={`h-full rounded-[6px] px-2.5 transition-colors ${
                  engine === val
                    ? "bg-[var(--jh-elevated)] font-medium text-[var(--jh-brand)] shadow-[var(--jh-sheen)]"
                    : "text-tx3 hover:text-tx"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <Button
            size="md"
            variant="outline"
            disabled={disabled || !hasPrompt}
            onClick={() => launch()}
            className={`h-9 rounded-[8px] px-3.5 ${
              hasPrompt
                ? "border-transparent bg-[var(--jh-brand)] font-semibold text-[color:var(--jh-brand-fg)] shadow-[0_2px_12px_var(--jh-brand-glow)] hover:border-transparent hover:bg-[var(--jh-brand)] hover:text-[color:var(--jh-brand-fg)] hover:brightness-110"
                : "bg-[var(--jh-subtle)]/70 text-tx3 disabled:opacity-65"
            }`}
          >
            <span>{t("去工作台执行", "Open in Workbench")}</span>
            <ArrowRight size={13} strokeWidth={1.9} />
          </Button>
        </div>
      </div>
      <div className="relative z-10 mt-2.5 flex flex-col gap-1.5 sm:flex-row sm:flex-wrap sm:items-center">
        <span className="shrink-0 text-[10px] font-medium tracking-wide text-tx3">{t("常用场景", "Presets")}</span>
        <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
          {presets.map((item) => (
            <button
              key={item}
              type="button"
              disabled={disabled}
              onClick={() => setPrompt(item)}
              className="group inline-flex items-center justify-between gap-2 rounded-md border border-[var(--jh-line)] bg-[var(--jh-canvas)]/80 px-2.5 py-1 text-left text-tx2 transition-[border-color,background-color,color] hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-brand-soft)] hover:text-tx max-sm:w-full"
            >
              <span className="min-w-0 truncate">{item}</span>
              <ArrowUpRight size={11} strokeWidth={1.8} className="shrink-0 text-tx3/70 transition-colors group-hover:text-accent sm:hidden" />
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

export function HomeView() {
  const [data, setData] = useState<LoadedState>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [pendingError, setPendingError] = useState("");
  const [manualRefreshTick, setManualRefreshTick] = useState(0);
  const detailsOpenRef = useRef(false);
  const [diagLoading, setDiagLoading] = useState(false);
  const setView = useUi((s) => s.setView);
  const openRun = useUi((s) => s.openRun);
  const openReview = useUi((s) => s.openReview);
  const setSettingsTab = useUi((s) => s.setSettingsTab);

  const openSource = useUi((s) => s.openSource);

  const loadDiagSummary = useCallback(async () => {
    setDiagLoading(true);
    try {
      const summary = await get<DiagSummary>("/api/system/diagnostics/summary?days=7");
      if (summary) {
        setData((current) => ({ ...current, diagSummary: summary }));
      }
    } catch {
      /* optional panel */
    } finally {
      setDiagLoading(false);
    }
  }, []);

  const refresh = useCallback(async (force = false) => {
    setLoading(true);
    setError("");
    setPendingError("");
    if (force) setManualRefreshTick((n) => n + 1);
    const runsState = useRuns.getState();
    const canReuseStoreRuns = !force && runsState.loadedAt > 0 && Date.now() - runsState.loadedAt < 30_000;
    const runsTask = canReuseStoreRuns
      ? Promise.resolve(runsState.runs.slice(0, 6))
      : useRuns
          .getState()
          .load({ force })
          .then(() => useRuns.getState().runs.slice(0, 6));

    const [overviewResult, pendingResult, systemResult, runsResult, sourcesResult] = await Promise.allSettled([
      loadOverview(),
      loadPending(5),
      loadSystemStatus(force),
      runsTask,
      get<unknown>("/api/sources"),
    ]);
    if (pendingResult.status === "rejected") {
      setPendingError(pendingResult.reason instanceof Error ? pendingResult.reason.message : tr("待审核列表读取失败"));
    }
    const primaryFailure =
      overviewResult.status === "rejected"
        ? overviewResult.reason
        : systemResult.status === "rejected"
          ? systemResult.reason
          : null;
    if (primaryFailure) {
      setError(primaryFailure instanceof Error ? primaryFailure.message : tr("状态读取失败"));
    }
    setData((current) => {
      const next: LoadedState = { ...current };
      if (pendingResult.status === "fulfilled") {
        next.pending = pendingResult.value;
        next.pendingTotal = pendingResult.value.length;
      }
      if (runsResult.status === "fulfilled") {
        next.recentRuns = runsResult.value;
      }
      if (sourcesResult.status === "fulfilled") {
        const allSrc = listOf<SourceScript>(sourcesResult.value, ["sources", "items"]);
        const enabledSrc = allSrc.filter((s) => Boolean(s.schedule_enabled));
        next.scheduledSources = enabledSrc.slice(0, 5);
        next.scheduledTotal = enabledSrc.length;
      }
      if (systemResult.status === "fulfilled") {
        const system = systemResult.value;
        next.lights = system.lights;
        next.version = String(system.status.app?.current_version ?? next.overview?.app_version ?? "");
        next.mode = String(system.status.app?.runtime_mode ?? "");
        next.providers = Number(system.status.providers_count ?? 0);
        next.proxies = Number(system.status.proxies_count ?? 0);
        next.mailboxes = Number(system.status.maildesk_cached_accounts ?? 0);
      }
      if (overviewResult.status === "fulfilled") {
        next.overview = overviewResult.value;
        next.version = next.version || String(overviewResult.value.app_version ?? "");
        next.fetchedAt = Date.now();
      } else if (!primaryFailure) {
        next.fetchedAt = Date.now();
      }
      return next;
    });
    if (detailsOpenRef.current && force) {
      void loadDiagSummary();
    }
    setLoading(false);
  }, [loadDiagSummary]);

  const retryPending = useCallback(async () => {
    setPendingError("");
    try {
      const pending = await loadPending(5);
      setData((current) => ({ ...current, pending, pendingTotal: pending.length }));
    } catch (err) {
      setPendingError(err instanceof Error ? err.message : tr("待审核列表读取失败"));
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refresh();
    }, 45_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const lights = data.lights;
  const allHealthy = useMemo(() => {
    if (!lights) return false;
    return lights.app.ok && lights.sandbox.ok && lights.gateway.ok && lights.browserOk;
  }, [lights]);

  const counts = data.overview;
  const showPending = Boolean(pendingError || data.pending.length > 0 || counts?.pending_approvals);

  const localeKey = useLocaleKey();
  const topbarStatus = useMemo(
    () =>
      data.fetchedAt > 0 ? (
        <span className="hidden whitespace-nowrap font-mono text-[10px] text-tx3 sm:inline">
          {tr("更新于")} {fmtRelative(data.fetchedAt / 1000)}
        </span>
      ) : null,
    [data.fetchedAt, localeKey],
  );
  const topbarActions = useMemo(
    () => (
      <>
        <Button
          size="sm"
          onClick={() => void refresh(true)}
          disabled={loading}
          aria-label={loading ? tr("刷新中") : tr("刷新状态")}
          title={loading ? tr("刷新中") : tr("刷新状态")}
        >
          <RefreshCw size={13} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
          <span className="max-sm:hidden">{loading ? tr("刷新中") : tr("刷新状态")}</span>
        </Button>
        <Button size="sm" variant="primary" onClick={() => openRun("")}>
          <Plus size={13} strokeWidth={1.8} />
          {tr("新建任务")}
        </Button>
      </>
    ),
    [loading, refresh, openRun, localeKey],
  );
  useTopbarSlot({ status: topbarStatus, actions: topbarActions });

  return (
    <div className="min-h-0 flex-1 overflow-auto bg-[var(--jh-canvas)] [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-[1180px] flex-col gap-3 px-3 py-4 sm:px-5">
        {error && (
          <p role="alert" className="rounded-md border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}
        {!loading && data.lights && data.providers === 0 && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-amber/35 bg-amber/10 px-3.5 py-2.5">
            <div className="min-w-0 flex-1">
              <div className="text-[11.5px] font-medium text-tx">{tr("尚未配置模型供应商")}</div>
              <p className="mt-0.5 text-[10.5px] text-tx3">{tr("先添加一个 OpenAI / Anthropic / Gemini 兼容模型供应商，即可开始执行任务。")}</p>
            </div>
            <Button size="sm" variant="primary" onClick={() => { setSettingsTab("providers"); setView("settings"); }}>
              <KeyRound size={12} />
              {tr("前往配置模型")}
            </Button>
          </div>
        )}

        <HomeQuickLauncher disabled={!loading && Boolean(data.lights) && data.providers === 0} />
        <Attention refreshed={manualRefreshTick} />
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <StatCard
            label={tr("凭据")}
            value={counts?.vault_entries}
            note={tr("0600 加密")}
            icon={KeyRound}
            iconClass="text-accent"
            iconBg="bg-[var(--jh-brand-soft)]"
            onClick={() => setView("vault")}
          />
          <StatCard
            label={tr("文档")}
            value={counts?.documents}
            note="Markdown"
            icon={FileText}
            iconClass="text-tx2"
            iconBg="bg-[var(--jh-subtle)]"
            onClick={() => setView("docs")}
          />
          <StatCard
            label={tr("源码")}
            value={counts?.source_scripts}
            note={tr("代理 / 邮箱池")}
            icon={Code2}
            iconClass="text-teal"
            iconBg="bg-[var(--jh-emerald-soft)]"
            onClick={() => setView("sources")}
          />
          <StatCard
            label={tr("待审核")}
            value={counts?.pending_approvals}
            note={tr("待复核")}
            icon={CheckCircle2}
            iconClass="text-amber"
            iconBg="bg-[var(--jh-amber-soft)]"
            highlight={Boolean(counts?.pending_approvals && counts.pending_approvals > 0)}
            onClick={() => openReview("")}
          />
        </div>
        <div className="grid items-stretch gap-3 lg:grid-cols-2">
            {showPending && (
            <Panel
              className="flex h-full flex-col"
              bodyClassName="flex-1"
              title={
                <span className="inline-flex items-center gap-1.5">
                  {tr("待审核")}
                  <span className="rounded-full bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-tx2">
                    {Math.max(counts?.pending_approvals ?? 0, data.pendingTotal)}
                  </span>
                </span>
              }
              extra={
                <button
                  type="button"
                  onClick={() => openReview("")}
                  className="inline-flex items-center gap-1 whitespace-nowrap text-[10.5px] text-accent hover:underline"
                >
                  {tr("查看全部")} →
                </button>
              }
            >
              {pendingError ? (
                <div role="alert" className="flex flex-wrap items-center gap-2 py-2 text-[11px] text-danger">
                  <span>{tr("待审核列表读取失败")}</span>
                  <Button size="sm" onClick={() => void retryPending()}>{tr("重试")}</Button>
                </div>
              ) : data.pending.length ? (
                data.pending.map((item) => (
                  <PendingRow key={item.id} item={item} onOpen={() => openReview(item.id)} />
                ))
              ) : loading && !counts ? (
                <div className="py-2 text-[11px] text-tx3">{tr("正在读取待审核提案…")}</div>
              ) : (
                <div className="flex items-center gap-2 py-2 text-[10.5px] text-tx3">
                  <CheckCircle2 size={14} strokeWidth={1.7} className="text-teal" />
                  {tr("暂无待审核提案")}
                </div>
              )}
            </Panel>
            )}
            <Panel
              className={showPending ? "flex h-full flex-col" : "flex h-full flex-col lg:col-span-2"}
              bodyClassName="flex-1"
              title={
                <span className="inline-flex items-center gap-1.5">
                  {tr("近期任务")}
                  <span className="rounded-full bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-tx2">
                    {data.recentRuns.length}
                  </span>
                </span>
              }
              extra={
                <button
                  type="button"
                  onClick={() => setView("chat")}
                  className="inline-flex items-center gap-1 whitespace-nowrap text-[10.5px] text-accent hover:underline"
                >
                  {tr("进入工作台")} →
                </button>
              }
            >
              {data.recentRuns.length ? (
                data.recentRuns.map((r) => {
                  const statusLabel =
                    r.status === "running"
                      ? tr("执行中")
                      : r.status === "waiting_for_human"
                        ? tr("等待人工")
                        : r.status === "completed"
                          ? tr("已完成")
                          : r.status === "stopped"
                            ? tr("已停止")
                            : r.status === "error"
                              ? tr("执行中断")
                              : r.status === "validation_failed"
                                ? tr("待核验")
                                : tr("待命");
                  const dotCls =
                    r.status === "running"
                      ? "bg-[var(--jh-brand)] jh-pulse-dot"
                      : r.status === "waiting_for_human" || r.status === "validation_failed"
                        ? "bg-[var(--jh-amber)]"
                        : r.status === "completed"
                          ? "bg-[var(--jh-emerald)]"
                          : r.status === "error"
                            ? "bg-[var(--jh-rose)]"
                            : "bg-[var(--jh-tx-3)]";
                  return (
                    <button
                      key={r.id}
                      type="button"
                      onClick={() => openRun(r.id)}
                      className="group flex w-full items-center gap-2.5 rounded-md border-b border-line px-1.5 py-2 text-left transition-colors last:border-0 hover:bg-[var(--jh-hover)]/60"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2">
                          <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${dotCls}`} aria-label={statusLabel} title={statusLabel} />
                          <span className="truncate text-[11.5px] font-medium text-tx">{r.title || r.id}</span>
                        </span>
                        <span className="mt-0.5 block truncate pl-3.5 font-mono text-[10px] text-tx3">
                          {statusLabel} · {fmtRelative(r.updated_at ?? 0)}
                        </span>
                      </span>
                      <span aria-hidden="true" className="flex-none text-[11px] text-tx3 group-hover:text-accent">→</span>
                    </button>
                  );
                })
              ) : (
                <div className="py-2 text-[10.5px] text-tx3">{tr("暂无近期任务记录")}</div>
              )}
            </Panel>
            {data.scheduledSources.length > 0 && (
              <Panel
                className="lg:col-span-2"
                title={tr("定时运行脚本")}
                extra={tr("{0} 个启用", data.scheduledTotal || data.scheduledSources.length)}
              >
                {data.scheduledSources.map((src) => (
                  <button
                    key={src.id}
                    type="button"
                    onClick={() => openSource(src.id)}
                    className="group flex w-full items-center gap-2 rounded-md border-b border-line px-1.5 py-1.5 text-left last:border-0 hover:bg-accent/8"
                  >
                    <Clock size={12} className="shrink-0 text-accent" />
                    <span className="min-w-0 flex-1 truncate text-[10.5px] text-tx2">{src.title || src.filename}</span>
                    <span className="shrink-0 font-mono text-[9.5px] text-tx3">
                      {src.last_run_status === "running"
                        ? tr("执行中")
                        : src.last_run_status === "succeeded"
                          ? tr("完成")
                          : src.last_run_status === "failed"
                            ? tr("失败")
                            : src.last_run_status === "stopped"
                              ? tr("已停止")
                              : tr("待命")}
                    </span>
                  </button>
                ))}
              </Panel>
            )}
          </div>
        <SiteArchive refreshed={manualRefreshTick} sandboxOk={lights?.sandbox.ok} />
        <details
          className="jh-surface group rounded-[11px] p-3.5"
          onToggle={(e) => {
            const nextOpen = e.currentTarget.open;
            detailsOpenRef.current = nextOpen;
            if (nextOpen && !data.diagSummary && !diagLoading) {
              void loadDiagSummary();
            }
          }}
        >
          <summary className="flex cursor-pointer list-none items-center gap-2 text-[12px] font-medium text-tx2 select-none [&::-webkit-details-marker]:hidden">
            <ChevronRight
              size={14}
              strokeWidth={1.8}
              className="shrink-0 text-tx3 transition-transform duration-150 group-open:rotate-90"
            />
            <span>{t("系统状态与统计", "System and usage")}</span>
            <Pill tone={lights ? (allHealthy ? "ok" : "warn") : "idle"} className="ml-1">
              <span className={`h-1.5 w-1.5 rounded-full ${lights ? (allHealthy ? "bg-teal" : "bg-amber") : "bg-tx3"}`} />
              {lights ? (allHealthy ? tr("核心服务正常") : tr("部分服务需要留意")) : tr("状态未知")}
            </Pill>
          </summary>
          <div className="mt-3 space-y-3">
        <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
          <MetricCard
            label={tr("运行中任务")}
            value={counts ? String(counts.runs_active) : "—"}
            note={counts ? tr("今日 {0} 个", counts.runs_today) : undefined}
            onClick={() => setView("chat")}
          />
          <MetricCard
            label={tr("待审核")}
            value={counts ? String(counts.pending_approvals) : "—"}
            note={tr("jinghong 提交的建议等你确认")}
            tone="amber"
            onClick={() => openReview("")}
          />
          <MetricCard
            label={tr("知识与源码")}
            value={counts ? String((counts.documents ?? 0) + (counts.source_scripts ?? 0)) : "—"}
            note={
              counts
                ? tr(
                    "文档 {0} 篇 · 源码 {1} 份 · 凭据 {2} 条",
                    counts.documents,
                    counts.source_scripts ?? 0,
                    counts.vault_entries
                  )
                : undefined
            }
            tone="accent"
            onClick={() => setView("docs")}
          />
          <MetricCard
            label={tr("累计任务")}
            value={counts ? String(counts.runs_total) : "—"}
            note={tr("本地保存的运行记录")}
            onClick={() => setView("chat")}
          />
        </div>
          <div className="grid items-start gap-3 lg:grid-cols-2">
            <Panel title={tr("系统与运行环境")} extra={<span className="font-mono tabular-nums">{data.version ? `v${data.version.replace(/^v/, "")}` : "—"}</span>}>
              {lights ? (
                <>
                  <HealthRow ok={lights.app.ok} name={tr("工作台服务")} detail={lights.app.label} />
                  <HealthRow ok={lights.sandbox.ok} name={tr("自动化沙盒")} detail={lights.sandbox.label} />
                  <HealthRow ok={lights.gateway.ok} name={tr("代理网关")} detail={lights.gateway.label} />
                  <HealthRow
                    ok={lights.camoucat.ok}
                    name={lights.defaultBrowserEngine === "firefox" ? "Camoucat (Firefox)" : "Camoucat"}
                    detail={lights.camoucat.label}
                  />
                  <HealthRow
                    ok={lights.chrome.ok}
                    name={lights.defaultBrowserEngine === "chrome" ? "Chrome (Patchright)" : "Chrome"}
                    detail={lights.chrome.label}
                  />
                </>
              ) : (
                <div className="py-3 text-[10.5px] text-tx3">{tr("正在检测…")}</div>
              )}
            </Panel>
            <Panel title={tr("本地运行信息")} extra={tr("部署环境")}>
              <dl className="text-[10.5px]">
                {[
                  [tr("版本"), data.version ? `v${data.version.replace(/^v/, "")}` : "—"],
                  [tr("运行模式"), data.mode || "overlay"],
                  [tr("模型提供方"), String(data.providers)],
                  [tr("代理池"), String(data.proxies)],
                  [tr("邮箱账号"), String(data.mailboxes)],
                ].map(([k, v]) => (
                  <div key={k} className="flex items-center justify-between gap-3 py-1">
                    <dt className="text-tx3">{k}</dt>
                    <dd className="truncate text-right font-mono text-[10px] text-tx2">{v}</dd>
                  </div>
                ))}
              </dl>
            </Panel>
          </div>
            {data.diagSummary && (
              <Panel
                title={tr("近 7 天模型成本与健康")}
                extra={tr("{0} 次调用", data.diagSummary.total_calls)}
              >
                <div className="grid grid-cols-3 gap-1.5 pb-1.5">
                  <div className="rounded-md bg-panel2/70 px-2 py-1.5">
                    <div className="text-[9px] text-tx3">{tr("估算费用")}</div>
                    <div className="font-mono text-[12px] font-semibold text-tx">
                      ${data.diagSummary.total_cost_usd.toFixed(4)}
                    </div>
                  </div>
                  <div className="rounded-md bg-panel2/70 px-2 py-1.5">
                    <div className="text-[9px] text-tx3">{tr("缓存命中")}</div>
                    <div className="font-mono text-[12px] font-semibold text-teal">
                      {Math.round(data.diagSummary.cache_hit_rate * 100)}%
                    </div>
                  </div>
                  <div className="rounded-md bg-panel2/70 px-2 py-1.5">
                    <div className="text-[9px] text-tx3">{tr("平均首字 / 错误率")}</div>
                    <div className="font-mono text-[11px] font-semibold text-tx2">
                      {data.diagSummary.avg_first_token_ms ? `${data.diagSummary.avg_first_token_ms}ms` : "—"}
                      {" · "}
                      {Math.round(data.diagSummary.error_rate * 100)}%
                    </div>
                  </div>
                </div>
                {data.diagSummary.by_model.slice(0, 3).map((m) => (
                  <div key={`${m.provider}-${m.model}-${m.protocol}`} className="flex items-center justify-between gap-2 border-t border-line/70 py-1 text-[10px]">
                    <span className="inline-flex min-w-0 items-center gap-1 truncate font-mono text-tx2">
                      <Gauge size={11} className="shrink-0 text-tx3" />
                      <span className="truncate">{m.model || m.provider || "model"}</span>
                    </span>
                    <span className="shrink-0 font-mono text-[9.5px] text-tx3">
                      {m.calls}x · ${m.cost_usd.toFixed(4)}
                    </span>
                  </div>
                ))}
              </Panel>
            )}

            <Button size="sm" onClick={() => { setSettingsTab("runtimes"); setView("settings"); }}>{tr("检查更新")}</Button>
          </div>
        </details>

        {!loading && !counts && !error && (
          <EmptyState icon={Gauge} title={tr("暂无统计数据")} desc={tr("后端未返回 overview 数据，请检查工作台服务是否正常。")}>
            <Button size="sm" onClick={() => void refresh()}>
              {tr("重试")}
            </Button>
          </EmptyState>
        )}
      </div>
    </div>
  );
}

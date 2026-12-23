import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  CheckCircle2,
  Clock,
  Code2,
  FileText,
  Gauge,
  KeyRound,
  RefreshCw,
  ArrowUpCircle,
  ShieldCheck,
} from "lucide-react";
import { Button, EmptyState, Panel, Pill } from "@/components/ui/primitives";
import { get, listOf } from "@/lib/api";
import { useUi } from "@/stores/ui";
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
  const cls = "rounded-[9px] border border-line bg-panel px-3 py-2.5 text-left transition-colors";
  if (onClick) {
    return (
      <button type="button" onClick={onClick} className={`${cls} hover:border-accent/40 hover:bg-panel2/60`}>
        <div className="text-[9.5px] text-tx3">{label}</div>
        <div className={`mt-0.5 text-[17px] leading-tight font-semibold tracking-tight ${color}`}>{value}</div>
        {note && <div className="mt-0.5 text-[9.5px] text-tx3">{note}</div>}
      </button>
    );
  }
  return (
    <div className={cls}>
      <div className="text-[9.5px] text-tx3">{label}</div>
      <div className={`mt-0.5 text-[17px] leading-tight font-semibold tracking-tight ${color}`}>{value}</div>
      {note && <div className="mt-0.5 text-[9.5px] text-tx3">{note}</div>}
    </div>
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
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group flex w-full items-center gap-2 rounded-md border-b border-line px-1.5 py-2.5 text-left last:border-0 hover:bg-accent/8"
    >
      <Pill tone={tone}>{label}</Pill>
      <span className="min-w-0 flex-1 truncate text-[10.5px] text-tx2">{item.title || item.site || tr("未命名提案")}</span>
      <span className="flex-none font-mono text-[9.5px] text-tx3">{fmtRelative(item.created_at)}</span>
      <span aria-hidden="true" className="flex-none text-[11px] text-tx3 transition-colors group-hover:text-accent">→</span>
    </button>
  );
}

export function HomeView() {
  const [data, setData] = useState<LoadedState>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [pendingError, setPendingError] = useState("");
  const setView = useUi((s) => s.setView);
  const openRun = useUi((s) => s.openRun);
  const openReview = useUi((s) => s.openReview);
  const setSettingsTab = useUi((s) => s.setSettingsTab);

  const openSource = useUi((s) => s.openSource);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError("");
    setPendingError("");
    const [overviewResult, pendingResult, systemResult, runsResult, sourcesResult, diagResult] = await Promise.allSettled([
      loadOverview(),
      loadPending(5),
      loadSystemStatus(),
      get<unknown>("/api/agent/runs?limit=6"),
      get<unknown>("/api/sources"),
      get<DiagSummary>("/api/system/diagnostics/summary?days=7"),
    ]);
    if (pendingResult.status === "fulfilled") {
      const pending = pendingResult.value;
      setData((current) => ({ ...current, pending, pendingTotal: pending.length }));
    } else {
      setPendingError(pendingResult.reason instanceof Error ? pendingResult.reason.message : tr("待审核列表读取失败"));
    }
    if (runsResult.status === "fulfilled") {
      setData((current) => ({ ...current, recentRuns: listOf<RunMeta>(runsResult.value, ["runs", "items"]).slice(0, 6) }));
    }
    if (sourcesResult.status === "fulfilled") {
      const allSrc = listOf<SourceScript>(sourcesResult.value, ["sources", "items"]);
      const enabledSrc = allSrc.filter((s) => Boolean(s.schedule_enabled));
      setData((current) => ({
        ...current,
        scheduledSources: enabledSrc.slice(0, 5),
        scheduledTotal: enabledSrc.length,
      }));
    }
    if (diagResult.status === "fulfilled" && diagResult.value) {
      setData((current) => ({ ...current, diagSummary: diagResult.value }));
    }
    if (systemResult.status === "fulfilled") {
      const system = systemResult.value;
      setData((current) => ({
        ...current,
        lights: system.lights,
        version: String(system.status.app?.current_version ?? current.overview?.app_version ?? ""),
        mode: String(system.status.app?.runtime_mode ?? ""),
        providers: Number(system.status.providers_count ?? 0),
        proxies: Number(system.status.proxies_count ?? 0),
        mailboxes: Number(system.status.maildesk_cached_accounts ?? 0),
      }));
    }
    if (overviewResult.status === "fulfilled") {
      const overview = overviewResult.value;
      setData((current) => ({
        ...current,
        overview,
        version: current.version || String(overview.app_version ?? ""),
        fetchedAt: Date.now(),
      }));
    }
    const primaryFailure = overviewResult.status === "rejected" ? overviewResult.reason : systemResult.status === "rejected" ? systemResult.reason : null;
    if (primaryFailure) {
      setError(primaryFailure instanceof Error ? primaryFailure.message : tr("状态读取失败"));
    } else {
      setData((current) => ({ ...current, fetchedAt: Date.now() }));
    }
    setLoading(false);
  }, []);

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
    return lights.app.ok && lights.sandbox.ok && lights.gateway.ok && lights.camoucat.ok;
  }, [lights]);

  const counts = data.overview;

  return (
    <div className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-[1180px] flex-col gap-3 px-3 py-4 sm:px-5">
        <header className="flex flex-wrap items-end gap-3">
          <div>
            <h2 className="text-[21px] font-semibold tracking-[-0.02em]">{tr("首页")}</h2>
            <p className="mt-1 text-[11.5px] text-tx3">{tr("本地工作台、自动化环境与知识库状态一览。")}</p>
          </div>
          <span className="flex-1" />
          {data.fetchedAt > 0 && (
            <span className="font-mono text-[9.5px] text-tx3">{tr("更新于")} {fmtRelative(data.fetchedAt / 1000)}</span>
          )}
          <Button size="sm" onClick={() => void refresh()} disabled={loading}>
            <RefreshCw size={14} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
            {loading ? tr("刷新中") : tr("刷新状态")}
          </Button>
        </header>

        {error && (
          <p role="alert" className="rounded-md border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}

        <div className="flex items-center gap-3 rounded-[11px] border border-line bg-panel px-4 py-3.5">
          <span className={`grid h-[36px] w-[36px] flex-none place-items-center rounded-[9px] border ${allHealthy ? "border-teal/25 bg-teal/10 text-teal" : "border-accent/30 bg-accent/12 text-accent"}`}>
            <ShieldCheck size={18} strokeWidth={1.7} />
          </span>
          <div className="min-w-0 flex-1">
            <b className="text-[12.5px]">
              {lights ? (allHealthy ? tr("核心服务正常") : tr("部分服务需要留意")) : loading ? tr("正在读取运行状态…") : tr("状态未知")}
            </b>
            <p className="mt-0.5 truncate text-[10.5px] text-tx3">
              {lights
                ? tr("沙盒{0} · 网关{1} · Camoucat {2}", lights.sandbox.ok ? tr("在线") : tr("离线"), lights.gateway.ok ? tr("在线") : tr("离线"), lights.camoucat.label)
                : tr("正在检测工作台、沙盒与网关")}
            </p>
          </div>
          <Pill tone={allHealthy ? "ok" : "warn"}>{allHealthy ? tr("运行正常") : tr("待检查")}</Pill>
        </div>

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

        <div className="grid items-start gap-2.5 lg:grid-cols-[1.25fr_1fr]">
          <div className="flex flex-col gap-2.5">
            <Panel title={tr("系统与运行环境")} extra={data.version ? `v${data.version.replace(/^v/, "")}` : "—"}>
              {lights ? (
                <>
                  <HealthRow ok={lights.app.ok} name={tr("工作台服务")} detail={lights.app.label} />
                  <HealthRow ok={lights.sandbox.ok} name={tr("自动化沙盒")} detail={lights.sandbox.label} />
                  <HealthRow ok={lights.gateway.ok} name={tr("代理网关")} detail={lights.gateway.label} />
                  <HealthRow ok={lights.camoucat.ok} name="Camoucat" detail={lights.camoucat.label} />
                </>
              ) : (
                <div className="py-3 text-[10.5px] text-tx3">{tr("正在检测…")}</div>
              )}
            </Panel>

            <Panel title={tr("待处理")} extra={tr("{0} 条待审核", Math.max(counts?.pending_approvals ?? 0, data.pendingTotal))}>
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
              {data.pending.length > 0 && (
                <div className="flex justify-end border-t border-line pt-2">
                  <Button size="sm" variant="ghost" onClick={() => openReview("")}>
                    {tr("查看全部待审核")}
                  </Button>
                </div>
              )}
            </Panel>
            <Panel title={tr("近期与活跃任务")} extra={tr("{0} 条", data.recentRuns.length)}>
              {data.recentRuns.length ? (
                data.recentRuns.map((r) => {
                  const active = r.status === "running" || r.status === "waiting_for_human";
                  return (
                    <button
                      key={r.id}
                      type="button"
                      onClick={() => openRun(r.id)}
                      className="group flex w-full items-center gap-2 rounded-md border-b border-line px-1.5 py-2 text-left last:border-0 hover:bg-accent/8"
                    >
                      <Pill tone={active ? "accent" : r.status === "error" ? "err" : "idle"}>
                        {r.status === "running"
                          ? tr("执行中")
                          : r.status === "waiting_for_human"
                            ? tr("等待人工")
                            : r.status === "completed"
                              ? tr("已完成")
                              : r.status === "stopped"
                                ? tr("已停止")
                                : r.status === "error"
                                  ? tr("执行中断")
                                  : tr("待命")}
                      </Pill>
                      <span className="min-w-0 flex-1 truncate text-[10.5px] text-tx2">{r.title || r.id}</span>
                      <span className="flex-none font-mono text-[9.5px] text-tx3">{fmtRelative(r.updated_at ?? 0)}</span>
                      <span aria-hidden="true" className="flex-none text-[11px] text-tx3 group-hover:text-accent">→</span>
                    </button>
                  );
                })
              ) : (
                <div className="py-2 text-[10.5px] text-tx3">{tr("暂无近期任务记录")}</div>
              )}
            </Panel>
          </div>

          <div className="flex flex-col gap-2.5">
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

            {data.scheduledSources.length > 0 && (
              <Panel title={tr("定时运行脚本")} extra={tr("{0} 个启用", data.scheduledTotal || data.scheduledSources.length)}>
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

            <Panel title={tr("快捷入口")} extra={tr("常用")}>
              <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,132px),1fr))] gap-1.5 sm:grid-cols-2">
                <Button size="sm" onClick={() => openRun("")}>
                  <Activity size={13} strokeWidth={1.7} />
                  {tr("新建任务")}
                </Button>
                <Button size="sm" onClick={() => setView("vault")}>
                  <KeyRound size={13} strokeWidth={1.7} />
                  {tr("保险库")}
                </Button>
                <Button size="sm" onClick={() => setView("docs")}>
                  <FileText size={13} strokeWidth={1.7} />
                  {tr("文档管理")}
                </Button>
                <Button size="sm" onClick={() => setView("sources")}>
                  <Code2 size={13} strokeWidth={1.7} />
                  {tr("源码管理")}
                </Button>
                <Button size="sm" onClick={() => { setSettingsTab("runtimes"); setView("settings"); }}>
                  <ArrowUpCircle size={13} strokeWidth={1.7} />
                  {tr("检查更新")}
                </Button>
              </div>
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
        </div>

        {!loading && !counts && !error && (
          <EmptyState title={tr("暂无统计数据")} desc={tr("后端未返回 overview 数据，请检查工作台服务是否正常。")}>
            <Button size="sm" onClick={() => void refresh()}>
              {tr("重试")}
            </Button>
          </EmptyState>
        )}
      </div>
    </div>
  );
}

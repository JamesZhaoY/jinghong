import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  CheckCircle2,
  Code2,
  FileText,
  KeyRound,
  RefreshCw,
  ArrowUpCircle,
  ShieldCheck,
} from "lucide-react";
import { Button, EmptyState, Panel, Pill } from "@/components/ui/primitives";
import { useUi } from "@/stores/ui";
import { fmtRelative } from "@/lib/format";
import type { OverviewCounts, Prompt } from "@/lib/types";
import { loadOverview, loadPending, loadSystemStatus, type RuntimeLights } from "./homeApi";

interface LoadedState {
  overview: OverviewCounts | null;
  pending: Prompt[];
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
}: {
  label: string;
  value: string;
  note?: string;
  tone?: "amber" | "accent";
}) {
  const color = tone === "amber" ? "text-amber" : tone === "accent" ? "text-accent" : "text-tx";
  return (
    <div className="rounded-[9px] border border-line bg-panel px-3 py-2.5">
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
      className="flex w-full items-center gap-2 border-b border-line px-0 py-1.5 text-left last:border-0 hover:bg-accent/6"
    >
      <Pill tone={tone}>{label}</Pill>
      <span className="min-w-0 flex-1 truncate text-[10.5px] text-tx2">{item.title || item.site || tr("未命名提案")}</span>
      <span className="flex-none font-mono text-[9.5px] text-tx3">{fmtRelative(item.created_at)}</span>
    </button>
  );
}

export function HomeView() {
  const [data, setData] = useState<LoadedState>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const setView = useUi((s) => s.setView);
  const openRun = useUi((s) => s.openRun);
  const setSettingsTab = useUi((s) => s.setSettingsTab);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [overview, pending, system] = await Promise.all([
        loadOverview(),
        loadPending(5).catch(() => [] as Prompt[]),
        loadSystemStatus(),
      ]);
      setData({
        overview,
        pending,
        lights: system.lights,
        version: String(system.status.app?.current_version ?? overview.app_version ?? ""),
        mode: String(system.status.app?.runtime_mode ?? ""),
        providers: Number(system.status.providers_count ?? 0),
        proxies: Number(system.status.proxies_count ?? 0),
        mailboxes: Number(system.status.maildesk_cached_accounts ?? 0),
        fetchedAt: Date.now(),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("状态读取失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 45_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const lights = data.lights;
  const allHealthy = useMemo(() => {
    if (!lights) return false;
    return lights.app.ok && lights.sandbox.ok && lights.gateway.ok && lights.camoufox.ok;
  }, [lights]);

  const counts = data.overview;

  return (
    <div className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-[1180px] flex-col gap-3 px-5 py-4">
        <header className="flex flex-wrap items-end gap-3">
          <div>
            <h2 className="text-[17px] font-semibold tracking-tight">{tr("首页")}</h2>
            <p className="mt-0.5 text-[11px] text-tx3">{tr("本地工作台、自动化环境与知识库状态一览。")}</p>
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

        <div className="flex items-center gap-3 rounded-[11px] border border-line bg-[linear-gradient(120deg,rgba(126,139,240,.10),transparent_60%)] px-4 py-3">
          <span className="grid h-[34px] w-[34px] flex-none place-items-center rounded-[9px] border border-accent/30 bg-accent/12 text-accent">
            <ShieldCheck size={18} strokeWidth={1.7} />
          </span>
          <div className="min-w-0 flex-1">
            <b className="text-[12.5px]">
              {lights ? (allHealthy ? tr("核心服务正常") : tr("部分服务需要留意")) : loading ? tr("正在读取运行状态…") : tr("状态未知")}
            </b>
            <p className="mt-0.5 truncate text-[10.5px] text-tx3">
              {lights
                ? tr("沙盒{0} · 网关{1} · Camoufox {2}", lights.sandbox.ok ? tr("在线") : tr("离线"), lights.gateway.ok ? tr("在线") : tr("离线"), lights.camoufox.label)
                : tr("正在检测工作台、沙盒与网关")}
            </p>
          </div>
          <Pill tone={allHealthy ? "ok" : "warn"}>{allHealthy ? tr("运行正常") : tr("待检查")}</Pill>
        </div>

        <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
          <MetricCard
            label={tr("运行中任务")}
            value={counts ? String(counts.runs_active) : "—"}
            note={counts ? tr("今日 {0} 个", counts.runs_today) : undefined}
          />
          <MetricCard
            label={tr("待审核")}
            value={counts ? String(counts.pending_approvals) : "—"}
            note={tr("jinghong 提交的建议等你确认")}
            tone="amber"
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
          />
          <MetricCard label={tr("累计任务")} value={counts ? String(counts.runs_total) : "—"} note={tr("本地保存的运行记录")} />
        </div>

        <div className="grid items-start gap-2.5 lg:grid-cols-[1.25fr_1fr]">
          <div className="flex flex-col gap-2.5">
            <Panel title={tr("系统与运行环境")} extra={data.version ? `v${data.version.replace(/^v/, "")}` : "—"}>
              {lights ? (
                <>
                  <HealthRow ok={lights.app.ok} name={tr("工作台服务")} detail={lights.app.label} />
                  <HealthRow ok={lights.sandbox.ok} name={tr("自动化沙盒")} detail={lights.sandbox.label} />
                  <HealthRow ok={lights.gateway.ok} name={tr("代理网关")} detail={lights.gateway.label} />
                  <HealthRow ok={lights.camoufox.ok} name="Camoufox" detail={lights.camoufox.label} />
                </>
              ) : (
                <div className="py-3 text-[10.5px] text-tx3">{tr("正在检测…")}</div>
              )}
            </Panel>

            <Panel title={tr("待处理")} extra={tr("{0} 条待审核", counts?.pending_approvals ?? data.pending.length)}>
              {data.pending.length ? (
                data.pending.map((item) => (
                  <PendingRow key={item.id} item={item} onOpen={() => setView("review")} />
                ))
              ) : (
                <div className="flex items-center gap-2 py-2 text-[10.5px] text-tx3">
                  <CheckCircle2 size={14} strokeWidth={1.7} className="text-teal" />
                  {tr("暂无待审核提案")}
                </div>
              )}
            </Panel>
          </div>

          <div className="flex flex-col gap-2.5">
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

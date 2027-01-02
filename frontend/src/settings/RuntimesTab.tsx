import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowDownToLine,
  ArrowUpCircle,
  ChevronRight,
  Copy,
  FileClock,
  RefreshCw,
  RotateCcw,
  Stethoscope,
  Terminal,
  Trash2,
  Wrench,
} from "lucide-react";
import { Button, Pill } from "@/components/ui/primitives";
import { useConfirm } from "@/components/ui/Dialog";
import { getResourceRailBadgeState, useSystemStatusStore } from "@/stores/systemStatus";
import { useUi } from "@/stores/ui";
import { useUpdate } from "@/stores/update";
import { toast } from "@/stores/toast";
import { copyText, fmtRelative } from "@/lib/format";
import { Markdown } from "@/chat/markdown";
import { cn } from "@/components/ui/cn";
import {
  appVersion,
  applyUpdate,
  camoucatAction,
  camoucatStatus,
  chromeAction,
  chromeStatus,
  loadSystemSettings,
  saveSystemSettings,
  changelog,
  checkAllUpdates,
  reaAction,
  reaLog,
  reaStatus,
  reaToolsDisable,
  reaToolsEnable,
  reaToolsRepair,
  reaToolsStatus,
  rollback,
  type AppVersionPayload,
  type ChangelogEntry,
  type ReaToolsStatus,
  type RuntimeStatus,
} from "./settingsApi";

export function needsRuntimeAutoCheck(res: {
  a?: { last_checked_at?: number } | null;
  c?: { last_checked_at?: number } | null;
  ch?: { last_checked_at?: number } | null;
  r?: { last_checked_at?: number } | null;
}): boolean {
  return Boolean(
    (res.a && !res.a.last_checked_at) ||
      (res.c && !res.c.last_checked_at) ||
      (res.ch && !res.ch.last_checked_at) ||
      (res.r && !res.r.last_checked_at)
  );
}

export function evaluateDefaultEngineSwitch(
  target: "chrome" | "firefox",
  current: "chrome" | "firefox",
  runtimes: {
    cf?: { installed?: boolean; running?: boolean; mode?: string } | null;
    chromeRt?: { installed?: boolean; running?: boolean; mode?: string } | null;
  }
): "noop" | "switch" | "installing" | "need_install" | "unavailable" {
  if (target === current) return "noop";
  const targetRt = target === "chrome" ? runtimes.chromeRt : runtimes.cf;
  if (!targetRt) return "unavailable";
  if (targetRt.running && (!targetRt.installed || targetRt.mode === "install")) return "installing";
  if (targetRt.installed) return "switch";
  return "need_install";
}

type LogTab = "changelog" | "exec";
type LogSource = "app" | "camoucat" | "chrome" | "rea" | "rea_tools";

function RuntimeCard({
  title,
  status,
  loading,
  onInstall,
  onRepair,
  onLog,
  logCount,
  logActive,
}: {
  title: string;
  status: RuntimeStatus | null;
  loading: boolean;
  onInstall: () => void;
  onRepair: () => void;
  onLog: () => void;
  logCount: number;
  logActive: boolean;
}) {
  const installed = Boolean(status?.installed);
  const running = Boolean(status?.running);
  const updateAvailable = Boolean(installed && status?.update_available);
  const runningLabel = (() => {
    if (!running) return "";
    if (status?.phase === "verifying") return tr("自检中");
    if (status?.mode === "update" || installed) return tr("更新中");
    return tr("安装中");
  })();

  return (
    <section className="jh-surface flex flex-col rounded-[11px] px-3.5 py-3">
      <header className="flex items-center gap-2">
        <h3 className="flex-1 text-[12px] font-semibold">{title}</h3>
        {running ? (
          <Pill tone="warn">{runningLabel}</Pill>
        ) : (
          <>
            <Pill tone={installed ? "ok" : "err"}>{installed ? tr("已安装") : tr("未安装")}</Pill>
            {updateAvailable && (
              <span
                className="inline-flex h-[21px] items-center gap-1 rounded-md border border-danger/30 bg-danger/12 px-2 text-[10px] font-semibold text-danger"
                title={status?.latest_version ? tr("最新版本 {0}", status.latest_version) : tr("有新版本可更新")}
              >
                <span className="h-[5px] w-[5px] rounded-full bg-danger" />
                {tr("新版本")}
              </span>
            )}
          </>
        )}
      </header>
      <p className="mt-1 font-mono text-[10.5px] leading-relaxed tabular-nums text-tx3">
        {loading
          ? tr("正在读取状态…")
          : status
            ? running && status.installing_version
              ? status.version && status.version !== status.installing_version
                ? tr("版本 {0} → {1}", status.version, status.installing_version)
                : tr("正在安装 {0}", status.installing_version)
              : tr(
                  "版本 {0}{1}{2}",
                  status.version || "—",
                  status.latest_version && (!installed || updateAvailable) ? tr(" · 最新 {0}", status.latest_version) : "",
                  updateAvailable ? tr(" · 有可用更新") : ""
                )
            : tr("状态不可用")}
      </p>
      {running && (
        <div className="mt-2 h-[3px] overflow-hidden rounded-full bg-accent/15">
          <div
            className="h-full rounded-full bg-[image:var(--btn-primary-bg)] transition-[width] duration-300"
            style={{ width: `${Math.max(0, Math.min(100, status?.progress ?? 0))}%` }}
          />
        </div>
      )}
      {status?.check_error ? (
        <div className="mt-1.5 text-[9.5px] text-danger">{status.check_error}</div>
      ) : status?.message ? (
        <div className="mt-1.5 text-[9.5px] text-tx3">{status.message}</div>
      ) : null}
      <div className="mt-auto flex flex-wrap gap-1.5 pt-2">
        {(!installed || updateAvailable) && (
          <Button size="sm" variant="primary" onClick={onInstall} disabled={running}>
            <ArrowDownToLine size={12} strokeWidth={1.7} />
            {installed ? tr("更新") : tr("安装")}
          </Button>
        )}
        <Button size="sm" onClick={onRepair} disabled={running}>
          <Wrench size={12} strokeWidth={1.7} />
          {tr("修复")}
        </Button>
        <Button
          size="sm"
          onClick={onLog}
          className={logActive ? "border-accent/45 bg-accent/10 text-accent" : undefined}
        >
          <Terminal size={12} strokeWidth={1.7} />
          {tr("日志")}
          {logCount > 0 && <span className="font-mono text-[9.5px] text-tx3">({logCount})</span>}
        </Button>
      </div>
    </section>
  );
}

function normVer(v: string | undefined) {
  return String(v ?? "").trim().replace(/^v/i, "");
}

export function RuntimesTab() {
  const [app, setApp] = useState<AppVersionPayload | null>(null);
  const [cf, setCf] = useState<RuntimeStatus | null>(null);
  const [chromeRt, setChromeRt] = useState<RuntimeStatus | null>(null);
  const [defaultEngine, setDefaultEngine] = useState<"chrome" | "firefox">("firefox");
  const [defaultChromeOs, setDefaultChromeOs] = useState<"windows" | "linux" | "macos">("windows");
  const [humanizeDefault, setHumanizeDefault] = useState<"off" | "balanced" | "strict">("balanced");
  const [rea, setRea] = useState<RuntimeStatus | null>(null);
  const [reaTools, setReaTools] = useState<ReaToolsStatus | null>(null);
  const sysStatus = useSystemStatusStore((s) => s.status);
  const resourceBadge = getResourceRailBadgeState(sysStatus);
  const [reaLogLines, setReaLogLines] = useState<string[]>([]);
  const [logTab, setLogTab] = useState<LogTab>("changelog");
  const [logSource, setLogSource] = useState<LogSource>("app");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");
  const [entries, setEntries] = useState<ChangelogEntry[]>([]);
  const [rawChangelog, setRawChangelog] = useState("");
  const [changelogAt, setChangelogAt] = useState(0);
  const [changelogCurrent, setChangelogCurrent] = useState("");
  const [changelogLoading, setChangelogLoading] = useState(false);
  const [openVersions, setOpenVersions] = useState<Record<string, boolean>>({});
  const { confirm, confirmNode } = useConfirm();
  const sharedUpdate = useUpdate((s) => s.available);
  const sharedLatest = useUpdate((s) => s.latest);
  const syncShared = useUpdate((s) => s.sync);
  const autoCheckedRef = useRef(false);
  const logSectionRef = useRef<HTMLElement | null>(null);
  const settingsWriteGenRef = useRef(0);

  const load = useCallback(async () => {
    const readGen = settingsWriteGenRef.current;
    try {
      const [a, c, r, rt, ch, sysSt] = await Promise.all([
        appVersion().catch(() => null),
        camoucatStatus().catch(() => null),
        reaStatus().catch(() => null),
        reaToolsStatus().catch(() => null),
        chromeStatus().catch(() => null),
        loadSystemSettings().catch(() => null),
      ]);
      if (a !== null) setApp(a);
      if (c !== null) setCf(c);
      if (r !== null) setRea(r);
      if (ch !== null) setChromeRt(ch);
      if (readGen === settingsWriteGenRef.current) {
        if (sysSt?.default_browser_engine === "chrome" || sysSt?.default_browser_engine === "firefox") {
          setDefaultEngine(sysSt.default_browser_engine);
        }
        if (sysSt?.default_chrome_os === "windows" || sysSt?.default_chrome_os === "linux" || sysSt?.default_chrome_os === "macos") {
          setDefaultChromeOs(sysSt.default_chrome_os);
        }
        if (sysSt?.humanize_default === "off" || sysSt?.humanize_default === "balanced" || sysSt?.humanize_default === "strict") {
          setHumanizeDefault(sysSt.humanize_default);
        } else if (sysSt) {
          setHumanizeDefault("balanced");
        }
      }
      if (rt) setReaTools(rt);
      return { a, c, ch, r, rt };
    } finally {
      setLoading(false);
    }
  }, []);

  const loadChangelog = useCallback(async (silent = false) => {
    setChangelogLoading(true);
    try {
      const res = await changelog();
      const parsed = Array.isArray(res.entries) ? res.entries : [];
      const fallback = String(res.content ?? res.text ?? "");
      setEntries(parsed);
      setRawChangelog(fallback);
      setChangelogCurrent(String(res.current ?? ""));
      setChangelogAt(Date.now());
      if (parsed.length > 0) {
        setOpenVersions((prev) => (Object.keys(prev).length ? prev : { [parsed[0].version]: true }));
      }
    } catch (err) {
      if (!silent) toast(err instanceof Error ? err.message : tr("读取更新记录失败"), true);
    } finally {
      setChangelogLoading(false);
    }
  }, []);

  const anyRunning = Boolean(app?.running || cf?.running || chromeRt?.running || rea?.running || reaTools?.running);
  const prevAnyRunningRef = useRef(false);

  useEffect(() => {
    if (prevAnyRunningRef.current && !anyRunning) {
      void useSystemStatusStore.getState().refreshStatus();
    }
    prevAnyRunningRef.current = anyRunning;
  }, [anyRunning]);

  useEffect(() => {
    void load().then((res) => {
      if (autoCheckedRef.current || !res) return;
      if (needsRuntimeAutoCheck(res)) {
        autoCheckedRef.current = true;
        void checkAllUpdates()
          .then((all) => {
            setApp(all.app);
            setCf(all.camoucat);
            if (all.chrome) setChromeRt(all.chrome);
            setRea(all.rea);
            syncShared(
              String(all.app.latest_version ?? ""),
              Boolean(all.app.update_available),
              String(all.app.check_error ?? "")
            );
          })
          .catch(() => {
            /* 离线或限流时静默回退，不干扰页面 */
          });
      }
    });
    void loadChangelog(true);
  }, [load, loadChangelog, syncShared]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void load();
    }, anyRunning ? 2_000 : 15_000);
    return () => window.clearInterval(timer);
  }, [load, anyRunning]);

  const openExecLog = useCallback(
    async (source: LogSource, scroll = true, skipFetch = false) => {
      setLogTab("exec");
      setLogSource(source);
      if (source === "rea" && !skipFetch) {
        try {
          const res = await reaLog();
          setReaLogLines(res.log ?? rea?.log ?? []);
        } catch (err) {
          setReaLogLines(rea?.log ?? []);
          toast(err instanceof Error ? err.message : tr("读取日志失败"), true);
        }
      }
      if (source === "rea_tools" && !skipFetch) {
        try {
          setReaTools(await reaToolsStatus());
        } catch {
          /* 保留上一次轮询到的状态与日志 */
        }
      }
      if (scroll) {
        requestAnimationFrame(() => {
          logSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
      }
    },
    [rea?.log]
  );

  async function doCheckUpdate() {
    setBusy("check");
    try {
      const res = await checkAllUpdates();
      setApp(res.app);
      setCf(res.camoucat);
      if (res.chrome) setChromeRt(res.chrome);
      setRea(res.rea);
      syncShared(
        String(res.app.latest_version ?? ""),
        Boolean(res.app.update_available),
        String(res.app.check_error ?? "")
      );
      const updates: string[] = [];
      if (res.app.update_available && res.app.latest_version) updates.push(`jinghong v${normVer(res.app.latest_version)}`);
      if (res.camoucat.installed && res.camoucat.update_available && res.camoucat.latest_version) {
        updates.push(`Camoucat ${res.camoucat.latest_version}`);
      }
      if (res.chrome?.installed && res.chrome?.update_available && res.chrome?.latest_version) {
        updates.push(`Chrome ${res.chrome.latest_version}`);
      }
      if (res.rea.installed && res.rea.update_available && res.rea.latest_version) {
        updates.push(`REA ${res.rea.latest_version}`);
      }
      toast(updates.length ? tr("发现新版本：{0}", updates.join(" · ")) : tr("已是最新版本"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("检查更新失败"), true);
    } finally {
      setBusy("");
    }
  }

  async function doUpdate() {
    const ok = await confirm({
      title: tr("应用更新？"),
      text: tr("更新会下载发布包并重启服务，正在运行的会话会被中断。"),
      okText: tr("开始更新"),
      tone: "primary",
    });
    if (!ok) return;
    setBusy("update");
    void openExecLog("app");
    try {
      const res = await applyUpdate(false);
      toast(res.message || tr("已开始更新"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("更新失败"), true);
    } finally {
      setBusy("");
    }
  }

  async function doRollback() {
    const ok = await confirm({
      title: tr("回滚到上一个版本？"),
      text: tr("会切回上一个已安装的发布版本并重启服务。"),
      okText: tr("回滚"),
      tone: "danger",
    });
    if (!ok) return;
    setBusy("rollback");
    void openExecLog("app");
    try {
      const res = await rollback(false);
      toast(res.message || tr("已开始回滚"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("回滚失败"), true);
    } finally {
      setBusy("");
    }
  }

  async function runRuntime(kind: "camoucat" | "chrome" | "rea", action: "install" | "repair") {
    setBusy(`${kind}:${action}`);
    void openExecLog(kind);
    try {
      const cur = kind === "camoucat" ? cf : kind === "chrome" ? chromeRt : rea;
      const installPayload =
        action === "install" && cur?.installed && cur?.update_available && cur?.latest_version
          ? { version: cur.latest_version, mode: "update" }
          : undefined;
      const res =
        kind === "camoucat"
          ? await camoucatAction(action, installPayload)
          : kind === "chrome"
            ? await chromeAction(action, installPayload)
            : await reaAction(action, installPayload);
      toast(res.message || (action === "install" ? tr("已开始安装/更新") : tr("已开始修复")));
      await load();
      if (kind === "rea") {
        const latestLog = await reaLog().catch(() => null);
        if (latestLog?.log) setReaLogLines(latestLog.log);
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("操作失败"), true);
    } finally {
      setBusy("");
    }
  }

  async function toggleReaTools(next: boolean) {
    if (next) {
      const ok = await confirm({
        title: bilingual("安装 REA 扩展分析工具？", "Install REA extended analyzers?"),
        text: bilingual(
          "将按需下载当前架构可用的外部分析器到数据卷，不打包进镜像；不需要时可随时移除。",
          "Downloads external analyzers supported on this architecture into the data volume without bloating the image; you can remove them anytime."
        ),
        okText: tr("安装"),
        tone: "primary",
      });
      if (!ok) return;
      setBusy("rea_tools:toggle");
      try {
        const res = await reaToolsEnable();
        setReaTools(res);
        toast(res.message || tr("已开始下载扩展分析工具"));
        void openExecLog("rea_tools", true, true);
      } catch (err) {
        toast(err instanceof Error ? err.message : tr("操作失败"), true);
      } finally {
        setBusy("");
      }
      return;
    }
    const isDownloading = Boolean(reaTools?.running);
    const ok = await confirm({
      title: isDownloading
        ? bilingual("取消下载 REA 扩展分析工具？", "Cancel REA extended analyzers download?")
        : bilingual("移除 REA 扩展分析工具？", "Remove REA extended analyzers?"),
      text: isDownloading
        ? bilingual(
            "将中止当前下载并清理已下载的临时文件，REA 会保持仅使用内置解析器的状态。",
            "Aborts the active download and cleans up partial files; REA will keep using only its built-in parsers."
          )
        : tr("将移除已下载的外部分析器，REA 会回到仅使用内置解析器的状态。"),
      okText: isDownloading ? bilingual("取消下载", "Cancel download") : bilingual("移除", "Remove"),
      tone: "danger",
    });
    if (!ok) return;
    setBusy("rea_tools:toggle");
    try {
      const res = await reaToolsDisable();
      setReaTools(res);
      toast(res.message || tr("已关闭并移除扩展分析工具"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("操作失败"), true);
    } finally {
      setBusy("");
    }
  }

  async function repairReaTools() {
    setBusy("rea_tools:repair");
    void openExecLog("rea_tools", true, true);
    try {
      const res = await reaToolsRepair();
      setReaTools(res);
      toast(res.message || tr("已开始重新下载扩展分析工具"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("操作失败"), true);
    } finally {
      setBusy("");
    }
  }

  const version = app?.current_version ?? "";
  const hasUpdate = app ? Boolean(app.update_available) : sharedUpdate;
  const latest = app?.latest_version || sharedLatest || "";
  const appRunning = Boolean(app?.running);
  const appLogs = app?.log ?? [];
  const cfLogs = cf?.log ?? [];
  const chromeLogs = chromeRt?.log ?? [];
  const reaLogs = rea?.log?.length ? rea.log : reaLogLines;
  const reaToolsLogs = reaTools?.log ?? [];
  const totalExecLogs = appLogs.length + cfLogs.length + chromeLogs.length + reaLogs.length + reaToolsLogs.length;

  const activeExecLines =
    logSource === "app"
      ? appLogs
      : logSource === "camoucat"
        ? cfLogs
        : logSource === "chrome"
          ? chromeLogs
          : logSource === "rea_tools"
          ? reaToolsLogs
          : reaLogs;
  const activeExecEmpty =
    logSource === "app"
      ? app?.last_update_result?.message ||
        tr("暂无更新执行日志。点击「检查更新」或「应用更新」后，这里会实时输出下载、校验与重载日志。")
      : tr("暂无日志");

  return (
    <div className="flex flex-col gap-2.5">
      {/* 上半区：组件与版本状态卡片 */}
      <section className="jh-surface rounded-[11px] px-3.5 py-3">
        <header className="flex flex-wrap items-center gap-2">
          <h3 className="flex-1 text-[12px] font-semibold">{tr("版本与环境")}</h3>
          {appRunning ? (
            <Pill tone="warn">{app?.phase || tr("处理中")}</Pill>
          ) : (
            <Pill tone={version ? "ok" : "idle"}>{version ? `v${normVer(version)}` : "—"}</Pill>
          )}
          {hasUpdate && (
            <span
              className="inline-flex h-[21px] items-center gap-1 rounded-md border border-danger/30 bg-danger/12 px-2 text-[10px] font-semibold text-danger"
              title={latest ? tr("最新版本 {0}", latest) : tr("有新版本可更新")}
            >
              <span className="h-[5px] w-[5px] rounded-full bg-danger" />
              {tr("新版本")}
            </span>
          )}
        </header>
        <p className="mt-1 text-[10.5px] leading-relaxed text-tx3">
          {tr("运行模式")} {app?.runtime_mode || "overlay"} {tr("· 最新")} {latest || tr("未知")}
          {hasUpdate ? tr(" · 有可用更新") : ""}
          {app?.active_code_root ? ` · ${app.active_code_root.split("/").slice(-1)[0]}` : ""}
        </p>

        {appRunning && (
          <div className="mt-2 h-[3px] overflow-hidden rounded-full bg-accent/15">
            <div
              className="h-full rounded-full bg-[image:var(--btn-primary-bg)] transition-[width] duration-300"
              style={{ width: `${Math.max(0, Math.min(100, app?.progress ?? 0))}%` }}
            />
          </div>
        )}

        {(app?.message || app?.check_error) && (
          <p className={cn("mt-1.5 text-[10px] leading-relaxed", app?.phase === "error" || app?.check_error ? "text-danger" : "text-tx2")}>
            {app?.message || app?.check_error}
          </p>
        )}

        {app?.docker_rebuild_required && (
          <div className="mt-2 rounded-md border border-amber/30 bg-amber/8 px-2.5 py-2 text-[10.5px] text-amber">
            <div className="flex items-start gap-1.5">
              <AlertTriangle size={13} strokeWidth={1.8} className="mt-0.5 shrink-0" />
              <div className="min-w-0 flex-1">
                <p className="font-medium">
                  {tr("目标版本调整了 Docker/依赖配置，需重建镜像更新")}
                  {app.changed_docker_files?.length ? `（${app.changed_docker_files.join(", ")}）` : ""}
                </p>
                {app.docker_rebuild_command && (
                  <div className="mt-1.5 flex items-center gap-1.5">
                    <code className="min-w-0 flex-1 truncate rounded border border-amber/25 bg-bg/70 px-1.5 py-0.5 font-mono text-[10px] text-tx2">
                      {app.docker_rebuild_command}
                    </code>
                    <button
                      type="button"
                      onClick={() =>
                        void copyText(app.docker_rebuild_command || "").then((ok) =>
                          toast(ok ? tr("已复制命令") : tr("复制失败"), !ok)
                        )
                      }
                      className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-amber/30 px-1.5 text-[10px] hover:bg-amber/12"
                    >
                      <Copy size={11} />
                      {tr("复制")}
                    </button>
                  </div>
                )}
              </div>
            </div>
          </div>
        )}

        <div className="mt-2 flex flex-wrap gap-1.5">
          <Button size="sm" variant="outline" onClick={() => void doCheckUpdate()} disabled={busy === "check" || appRunning}>
            <RefreshCw size={12} strokeWidth={1.7} className={busy === "check" ? "animate-spin" : undefined} />
            {tr("检查更新")}
          </Button>
          {hasUpdate && (
            <Button
              size="sm"
              variant={app?.docker_rebuild_required ? "outline" : "primary"}
              onClick={() => void doUpdate()}
              disabled={busy === "update" || appRunning}
            >
              <ArrowUpCircle size={12} strokeWidth={1.7} />
              {tr("应用更新")}
            </Button>
          )}
          <Button size="sm" onClick={() => void doRollback()} disabled={busy === "rollback" || appRunning}>
            <RotateCcw size={12} strokeWidth={1.7} />
            {tr("回滚")}
          </Button>
          <Button
            size="sm"
            onClick={() => void openExecLog("app")}
            className={logTab === "exec" && logSource === "app" ? "border-accent/45 bg-accent/10 text-accent" : undefined}
          >
            <Terminal size={12} strokeWidth={1.7} />
            {tr("日志")}
            {appLogs.length > 0 && <span className="font-mono text-[9.5px] text-tx3">({appLogs.length})</span>}
          </Button>
        </div>

        {hasUpdate && app?.release_notes && (
          <div className="mt-2.5 rounded-md border border-accent/25 bg-accent/5 px-2.5 py-2">
            <div className="mb-1 flex items-center justify-between gap-2 text-[10.5px]">
              <span className="font-medium text-accent">
                {tr("新版本说明")} · {app.release_name || latest}
              </span>
              {app.release_url && (
                <a
                  href={app.release_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-[10px] text-tx3 hover:text-accent hover:underline"
                >
                  GitHub Release ↗
                </a>
              )}
            </div>
            <div className="max-h-[200px] overflow-auto text-[11.5px] text-tx2">
              <Markdown text={app.release_notes} />
            </div>
          </div>
        )}
      </section>

      <div className="grid items-stretch gap-2.5 lg:grid-cols-3">
        <RuntimeCard
          title="Camoucat (Firefox)"
          status={cf}
          loading={loading}
          onInstall={() => void runRuntime("camoucat", "install")}
          onRepair={() => void runRuntime("camoucat", "repair")}
          onLog={() => void openExecLog("camoucat")}
          logCount={cfLogs.length}
          logActive={logTab === "exec" && logSource === "camoucat"}
        />
        <RuntimeCard
          title={bilingual("Chrome 159 + Patchright", "Chrome 159 + Patchright")}
          status={chromeRt}
          loading={loading}
          onInstall={() => void runRuntime("chrome", "install")}
          onRepair={() => void runRuntime("chrome", "repair")}
          onLog={() => void openExecLog("chrome")}
          logCount={chromeLogs.length}
          logActive={logTab === "exec" && logSource === "chrome"}
        />
        <RuntimeCard
          title="REA"
          status={rea}
          loading={loading}
          onInstall={() => void runRuntime("rea", "install")}
          onRepair={() => void runRuntime("rea", "repair")}
          onLog={() => void openExecLog("rea")}
          logCount={reaLogs.length}
          logActive={logTab === "exec" && logSource === "rea"}
        />
      </div>

      <section className="jh-surface flex flex-col gap-3 rounded-[11px] px-3.5 py-3">
        <div className="flex flex-wrap items-center gap-3">
          <div className="min-w-[220px] flex-1">
            <h3 className="text-[12px] font-semibold">{bilingual("默认浏览器引擎", "Default browser engine")}</h3>
            <p className="mt-1 text-[10.5px] leading-relaxed text-tx3">
              {bilingual(
                "执行任务未单独指定引擎时使用该默认值；也可以在输入框「任务设置」或手动启动浏览器时临时指定 Chrome 或 Firefox。",
                "Used when a task does not specify an engine. You can also pick Chrome or Firefox per task in Task settings."
              )}
            </p>
          </div>
          <div className="flex items-center gap-1 rounded-lg border border-line bg-bg p-1">
            {(["firefox", "chrome"] as const).map((eng) => {
              const rt = eng === "chrome" ? chromeRt : cf;
              const isSelected = defaultEngine === eng;
              const statusKnown = !loading && Boolean(rt);
              const isInstalled = Boolean(rt?.installed);
              const isRunning = Boolean(rt?.running);
              const isFirstInstalling = isRunning && (!isInstalled || rt?.mode === "install");
              const isReadyToSwitch = isInstalled && !isFirstInstalling;
              const label = eng === "chrome" ? "Chrome + Patchright" : "Firefox (Camoucat)";
              return (
                <button
                  key={eng}
                  type="button"
                  disabled={busy === "default_engine" || loading}
                  aria-pressed={isSelected}
                  title={
                    statusKnown && !isReadyToSwitch && !isSelected
                      ? isFirstInstalling
                        ? bilingual(`${label} 正在安装中，完成后可切换`, `${label} is installing; switch once complete`)
                        : bilingual(`${label} 尚未安装，点击可确认并开始安装`, `${label} is not installed; click to install first`)
                      : undefined
                  }
                  onClick={async () => {
                    const action = evaluateDefaultEngineSwitch(eng, defaultEngine, { cf, chromeRt });
                    if (action === "noop") return;
                    if (action === "unavailable") {
                      toast(
                        bilingual(
                          `暂无法确认 ${label} 安装状态，请稍后刷新重试`,
                          `Unable to verify ${label} installation status; please refresh and retry`
                        ),
                        true
                      );
                      return;
                    }
                    if (action === "installing") {
                      toast(
                        bilingual(
                          `${label} 正在安装中，请等待安装完成后再切换为默认引擎`,
                          `${label} is installing; please switch after installation finishes`
                        ),
                        true
                      );
                      return;
                    }
                    if (action === "need_install") {
                      const ok = await confirm({
                        title: bilingual(`${label} 尚未安装`, `${label} is not installed`),
                        text: bilingual(
                          `切换默认引擎前需先安装 ${label}，避免系统浏览器状态变为未就绪。是否立即开始安装？`,
                          `${label} must be installed before setting it as default so tasks do not fail. Install it now?`
                        ),
                        okText: tr("开始安装"),
                        tone: "primary",
                      });
                      if (ok) {
                        void runRuntime(eng === "chrome" ? "chrome" : "camoucat", "install");
                      }
                      return;
                    }
                    const prev = defaultEngine;
                    settingsWriteGenRef.current += 1;
                    setDefaultEngine(eng);
                    setBusy("default_engine");
                    try {
                      await saveSystemSettings({ default_browser_engine: eng });
                      void useSystemStatusStore.getState().refreshStatus();
                      toast(
                        eng === "chrome"
                          ? bilingual("默认引擎已切换为 Chrome", "Default engine switched to Chrome")
                          : bilingual("默认引擎已切换为 Firefox", "Default engine switched to Firefox")
                      );
                    } catch (err) {
                      setDefaultEngine(prev);
                      toast(err instanceof Error ? err.message : tr("保存失败"), true);
                    } finally {
                      setBusy("");
                    }
                  }}
                  className={
                    "inline-flex items-center gap-1.5 whitespace-nowrap rounded-md px-3 py-1 text-[11px] font-medium transition-colors " +
                    (isSelected
                      ? "bg-accent/15 text-accent"
                      : !statusKnown || isReadyToSwitch
                        ? "text-tx3 hover:text-tx"
                        : "text-tx3/70 hover:text-tx2")
                  }
                >
                  <span>{label}</span>
                  {statusKnown && !isReadyToSwitch && !isSelected && (
                    <span className="rounded border border-line px-1 py-px text-[9px] text-tx3">
                      {isFirstInstalling ? tr("安装中") : tr("未安装")}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-3 border-t border-line pt-3">
          <div className="min-w-[220px] flex-1">
            <h3 className="text-[12px] font-semibold">{bilingual("Chrome 默认指纹系统", "Chrome default OS fingerprint")}</h3>
            <p className="mt-1 text-[10.5px] leading-relaxed text-tx3">
              {bilingual(
                "默认模拟 Windows（对齐 UA、Client Hints、navigator.platform 并复用原生 Windows 字体）；Linux x86_64 具有最高跨层一致性，可在「任务设置」中按单次任务覆盖。",
                "Defaults to Windows (aligned UA, Client Hints, navigator.platform & bundled Windows fonts). Linux x86_64 offers the highest internal consistency; overridable per task in Task settings."
              )}
            </p>
          </div>
          <div className="flex items-center gap-1 rounded-lg border border-line bg-bg p-1">
            {([
              ["windows", "Windows"],
              ["linux", "Linux x86_64"],
              ["macos", "macOS"],
            ] as const).map(([osKey, label]) => (
              <button
                key={osKey}
                type="button"
                disabled={busy === "default_chrome_os"}
                onClick={async () => {
                  const prev = defaultChromeOs;
                  settingsWriteGenRef.current += 1;
                  setDefaultChromeOs(osKey);
                  setBusy("default_chrome_os");
                  try {
                    await saveSystemSettings({ default_chrome_os: osKey });
                    toast(bilingual(`Chrome 默认指纹系统已切换为 ${label}`, `Chrome default OS switched to ${label}`));
                  } catch (err) {
                    setDefaultChromeOs(prev);
                    toast(err instanceof Error ? err.message : tr("保存失败"), true);
                  } finally {
                    setBusy("");
                  }
                }}
                className={"whitespace-nowrap rounded-md px-3 py-1 text-[11px] font-medium transition-colors " + (defaultChromeOs === osKey ? "bg-accent/15 text-accent" : "text-tx3 hover:text-tx")}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-3 border-t border-line pt-3">
          <div className="min-w-[220px] flex-1">
            <h3 className="text-[12px] font-semibold">{bilingual("浏览器拟人化输入", "Browser input humanization")}</h3>
            <p className="mt-1 text-[10.5px] leading-relaxed text-tx3">
              {bilingual(
                "控制双引擎点击、输入、滚动与验证码点选的轨迹和时序；默认「均衡」走贝塞尔曲线与随机按键节奏，「严格」更慢适合高风控站点，「关闭」为极速直达，可在任务设置中按轮次覆盖。",
                "Controls pointer trajectory and typing timing for clicks, typing, scrolling & captcha clicks across both engines. Balanced (default) uses Bezier paths; Strict is slower for high-risk sites; Off is fastest. Overridable per turn in Task settings."
              )}
            </p>
          </div>
          <div className="flex items-center gap-1 rounded-lg border border-line bg-bg p-1">
            {([
              ["off", bilingual("关闭", "Off")],
              ["balanced", bilingual("均衡", "Balanced")],
              ["strict", bilingual("严格", "Strict")],
            ] as const).map(([hzKey, label]) => (
              <button
                key={hzKey}
                type="button"
                disabled={busy === "humanize_default"}
                onClick={async () => {
                  const prev = humanizeDefault;
                  settingsWriteGenRef.current += 1;
                  setHumanizeDefault(hzKey);
                  setBusy("humanize_default");
                  try {
                    await saveSystemSettings({ humanize_default: hzKey });
                    toast(bilingual(`默认拟人化档位已切换为「${label}」`, `Default input humanization switched to ${label}`));
                  } catch (err) {
                    setHumanizeDefault(prev);
                    toast(err instanceof Error ? err.message : tr("保存失败"), true);
                  } finally {
                    setBusy("");
                  }
                }}
                className={"whitespace-nowrap rounded-md px-3 py-1 text-[11px] font-medium transition-colors " + (humanizeDefault === hzKey ? "bg-accent/15 text-accent" : "text-tx3 hover:text-tx")}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </section>

      <section className="jh-surface flex flex-col rounded-[11px] px-3.5 py-3">
        <header className="flex items-center gap-2">
          <h3 className="flex-1 text-[12px] font-semibold">{tr("REA 扩展分析工具")}</h3>
          {reaTools?.running ? (
            <Pill tone="warn">{tr("下载中")}</Pill>
          ) : reaTools?.phase === "error" ? (
            <Pill tone="err">{bilingual("安装异常", "Install error")}</Pill>
          ) : (
            <Pill tone={reaTools?.installed ? "ok" : "idle"}>
              {reaTools?.installed ? tr("已安装") : tr("未安装")}
            </Pill>
          )}
        </header>
        <p className="mt-1 text-[10.5px] leading-relaxed text-tx3">
          {bilingual(
            "按需安装到数据卷的外部分析器（不随镜像打包），不需要时可随时移除。",
            "Optional external analyzers installed into the data volume on demand (not bundled in the image); removable anytime."
          )}
        </p>
        {reaTools?.running && (
          <div className="mt-2 h-[3px] overflow-hidden rounded-full bg-accent/15">
            <div
              className="h-full rounded-full bg-[image:var(--btn-primary-bg)] transition-[width] duration-300"
              style={{ width: `${Math.max(0, Math.min(100, reaTools?.progress ?? 0))}%` }}
            />
          </div>
        )}
        {reaTools?.message ? (
          <p
            className={cn(
              "mt-1.5 text-[10px] leading-relaxed",
              reaTools.phase === "error" ? "text-danger" : "text-tx2"
            )}
          >
            {reaTools.message}
          </p>
        ) : null}
        {reaTools?.components?.length ? (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {reaTools.components.map((c) => (
              <span
                key={c.id}
                title={c.error || undefined}
                className={cn(
                  "inline-flex h-[21px] items-center gap-1.5 rounded-md border px-2 text-[10px] font-medium",
                  c.installed
                    ? "border-line bg-bg/60 text-tx2"
                    : c.error
                      ? "border-danger/30 bg-danger/10 text-danger"
                      : "border-line bg-bg/40 text-tx3"
                )}
              >
                <span
                  className={cn(
                    "h-[5px] w-[5px] rounded-full",
                    c.installed ? "bg-teal" : c.error ? "bg-danger" : "bg-tx3/45"
                  )}
                />
                {c.name}
                <span className="font-mono text-[9.5px] text-tx3">{c.version}</span>
              </span>
            ))}
          </div>
        ) : null}
        {reaTools?.components?.some((c) => c.error) ? (
          <ul className="mt-1.5 flex flex-col gap-1 rounded-md border border-danger/25 bg-danger/6 px-2.5 py-1.5 text-[10px] leading-relaxed text-danger">
            {reaTools.components
              .filter((c) => c.error)
              .map((c) => (
                <li key={c.id} className="break-words">
                  <span className="font-semibold">{c.name}</span>：{c.error}
                </li>
              ))}
          </ul>
        ) : null}
        <div className="mt-auto flex flex-wrap gap-1.5 pt-2">
          {reaTools?.running ? (
            <Button
              size="sm"
              variant="danger"
              onClick={() => void toggleReaTools(false)}
              disabled={busy === "rea_tools:toggle"}
            >
              {bilingual("取消下载", "Cancel download")}
            </Button>
          ) : !reaTools?.installed && !reaTools?.enabled ? (
            <Button
              size="sm"
              variant="primary"
              onClick={() => void toggleReaTools(true)}
              disabled={busy === "rea_tools:toggle" || !reaTools}
            >
              <ArrowDownToLine size={12} strokeWidth={1.7} />
              {tr("安装")}
            </Button>
          ) : (
            <>
              <Button
                size="sm"
                onClick={() => void repairReaTools()}
                disabled={busy === "rea_tools:repair" || busy === "rea_tools:toggle"}
              >
                <Wrench size={12} strokeWidth={1.7} />
                {tr("修复")}
              </Button>
              <Button
                size="sm"
                variant="danger"
                onClick={() => void toggleReaTools(false)}
                disabled={busy === "rea_tools:toggle" || busy === "rea_tools:repair"}
              >
                <Trash2 size={12} strokeWidth={1.7} />
                {bilingual("移除", "Remove")}
              </Button>
            </>
          )}
          <Button
            size="sm"
            onClick={() => void openExecLog("rea_tools")}
            className={
              logTab === "exec" && logSource === "rea_tools"
                ? "border-accent/45 bg-accent/10 text-accent"
                : undefined
            }
          >
            <Terminal size={12} strokeWidth={1.7} />
            {tr("日志")}
            {reaToolsLogs.length > 0 && (
              <span className="font-mono text-[9.5px] text-tx3">({reaToolsLogs.length})</span>
            )}
          </Button>
        </div>
      </section>

      {busy === "camoucat:repair" || busy === "chrome:repair" || busy === "rea:repair" ? (
        <p className="flex items-center gap-1.5 text-[10px] text-tx3">
          <Stethoscope size={12} strokeWidth={1.7} />
          {tr("正在修复运行环境，页面会自动刷新状态。")}
        </p>
      ) : null}

      {/* 资源监控快捷入口（完整面板位于独立「资源监控」标签页） */}
      <section className="jh-surface flex flex-wrap items-center justify-between gap-2 rounded-[11px] px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <Activity size={14} strokeWidth={1.8} className="shrink-0 text-accent" />
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h3 className="text-[12px] font-semibold text-tx">{tr("资源泄漏巡检与回收")}</h3>
              {resourceBadge.state === "error" ? (
                <Pill tone="err">{tr("探针异常")}</Pill>
              ) : resourceBadge.state === "leaks" ? (
                <Pill tone="warn">{tr("发现 {0} 项泄漏", resourceBadge.count)}</Pill>
              ) : (
                <Pill tone="ok">{tr("健康")}</Pill>
              )}
            </div>
            <p className="mt-0.5 text-[10.5px] text-tx3">
              {bilingual("已升级至独立「资源监控」面板，支持快照倒计时与近期回收历史查看。", "Moved to the dedicated Resources tab with snapshot countdown and reclaim history.")}
            </p>
          </div>
        </div>
        <Button size="sm" variant="outline" onClick={() => useUi.getState().setSettingsTab("resources")}>
          {bilingual("前往资源监控", "Open Resources")}
        </Button>
      </section>

      {/* 下半区：统一日志面板（版本更新日志 + 执行日志） */}
      <section ref={logSectionRef} className="jh-surface rounded-[11px] px-3.5 py-3">
        <header className="flex flex-wrap items-center justify-between gap-2">
          <div role="tablist" aria-label={tr("日志")} className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-bg/70 p-0.5">
            <button
              type="button"
              role="tab"
              aria-selected={logTab === "changelog"}
              onClick={() => setLogTab("changelog")}
              className={cn(
                "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                logTab === "changelog" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
              )}
            >
              <FileClock size={12} strokeWidth={1.7} />
              {tr("版本更新日志")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={logTab === "exec"}
              onClick={() => void openExecLog(logSource, false)}
              className={cn(
                "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                logTab === "exec" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
              )}
            >
              <Terminal size={12} strokeWidth={1.7} />
              {tr("执行日志")}
              {anyRunning && <span className="h-[5px] w-[5px] animate-pulse rounded-full bg-amber" />}
              {totalExecLogs > 0 && <span className="font-mono text-[9.5px] text-tx3">({totalExecLogs})</span>}
            </button>
          </div>

          {logTab === "changelog" ? (
            <div className="flex items-center gap-2">
              {changelogAt > 0 && (
                <span className="text-[10px] text-tx3">
                  {tr("当前")} v{normVer(changelogCurrent || version) || "—"} · {tr("{0}读取", fmtRelative(changelogAt / 1000))}
                </span>
              )}
              <Button size="sm" onClick={() => void loadChangelog(false)} disabled={changelogLoading}>
                <RefreshCw size={11} strokeWidth={1.7} className={changelogLoading ? "animate-spin" : undefined} />
                {tr("刷新")}
              </Button>
            </div>
          ) : (
            <div className="flex flex-wrap items-center gap-1.5">
              {(
                [
                  { id: "app", label: "jinghong", count: appLogs.length, running: appRunning },
                  { id: "camoucat", label: "Camoucat", count: cfLogs.length, running: Boolean(cf?.running) },
                  { id: "chrome", label: "Chrome", count: chromeLogs.length, running: Boolean(chromeRt?.running) },
                  { id: "rea", label: "REA", count: reaLogs.length, running: Boolean(rea?.running) },
                  { id: "rea_tools", label: tr("REA 扩展"), count: reaToolsLogs.length, running: Boolean(reaTools?.running) },
                ] as const
              ).map((src) => (
                <button
                  key={src.id}
                  type="button"
                  onClick={() => void openExecLog(src.id, false)}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[10.5px] font-medium transition-colors",
                    logSource === src.id
                      ? "border-accent/45 bg-accent/12 text-accent"
                      : "border-line bg-bg/50 text-tx3 hover:text-tx"
                  )}
                >
                  {src.running && <span className="h-[5px] w-[5px] animate-pulse rounded-full bg-amber" />}
                  <span>{src.label}</span>
                  {src.count > 0 && <span className="font-mono text-[9.5px] opacity-80">({src.count})</span>}
                </button>
              ))}
              {logSource === "app" && app?.last_update_result?.at ? (
                <span className="ml-1 text-[10px] text-tx3">
                  {tr("上次更新：{0}", fmtRelative(app.last_update_result.at))}
                </span>
              ) : null}
            </div>
          )}
        </header>

        {logTab === "changelog" ? (
          changelogLoading && !entries.length && !rawChangelog ? (
            <p className="mt-2.5 text-[10.5px] text-tx3">{tr("正在读取更新日志…")}</p>
          ) : entries.length > 0 ? (
            <div className="mt-2.5 flex flex-col gap-1.5">
              {entries.map((entry, idx) => {
                const isCurrent = normVer(entry.version) === normVer(changelogCurrent || version);
                const isOpen = openVersions[entry.version] ?? idx === 0;
                return (
                  <div key={`${entry.version}-${idx}`} className="overflow-hidden rounded-md border border-line bg-bg/60">
                    <button
                      type="button"
                      aria-expanded={isOpen}
                      onClick={() => setOpenVersions((prev) => ({ ...prev, [entry.version]: !isOpen }))}
                      className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left transition-colors hover:bg-accent/6"
                    >
                      <ChevronRight
                        size={12}
                        strokeWidth={1.8}
                        className={cn("shrink-0 text-tx3 transition-transform duration-150", isOpen && "rotate-90")}
                      />
                      <span className="shrink-0 font-mono text-[11px] font-semibold text-tx">{entry.version}</span>
                      {isCurrent && <Pill tone="ok">{tr("当前版本")}</Pill>}
                      {entry.headline ? (
                        <span className="min-w-0 flex-1 truncate text-[11px] text-tx2">{entry.headline}</span>
                      ) : (
                        <span className="flex-1" />
                      )}
                      {entry.date && <span className="shrink-0 font-mono text-[10px] text-tx3">{entry.date}</span>}
                    </button>
                    {isOpen && entry.body && (
                      <div className="border-t border-line/80 px-3 py-2 text-[11.5px] text-tx2">
                        <Markdown text={entry.body} />
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          ) : rawChangelog ? (
            <pre className="mt-2.5 max-h-[280px] overflow-auto rounded-md border border-line bg-bg p-2.5 font-mono text-[10px] leading-relaxed whitespace-pre-wrap text-tx2">
              {rawChangelog}
            </pre>
          ) : (
            <p className="mt-2.5 text-[10.5px] text-tx3">{tr("更新记录为空。")}</p>
          )
        ) : (
          <pre className="mt-2.5 max-h-[260px] overflow-auto rounded-md border border-line bg-bg p-2.5 font-mono text-[10px] leading-relaxed whitespace-pre-wrap text-tx2">
            {activeExecLines.length ? activeExecLines.slice(-120).join("\n") : activeExecEmpty}
          </pre>
        )}
      </section>

      {confirmNode}
    </div>
  );
}

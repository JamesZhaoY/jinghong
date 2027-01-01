import { tr } from "@/i18n";
import { useLocaleKey, bilingual, toggleLocale } from "@/i18n/locale";
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Command } from "cmdk";
import {
  type LucideIcon,
  Activity,
  Code2,
  FileText,
  KeyRound,
  Mail,
  MessagesSquare,
  Minimize2,
  Languages,
  Palette,
  PanelLeft,
  PanelLeftOpen,
  PanelRight,
  Rows2,
  Settings,
  SunMoon,
  Search,
  MonitorPlay,
  RefreshCw,
  Plus,
} from "lucide-react";
import { useUi } from "@/stores/ui";
import { useEvents } from "@/stores/events";
import { THEME_PRESETS } from "@/styles/themes";
import { viewNames, views } from "./navigation";
import { get } from "@/lib/api";
import { toast } from "@/stores/toast";

interface GlobalSearchRun {
  id: string;
  title: string;
  status: string;
}

interface GlobalSearchDoc {
  id: string;
  site: string;
  title: string;
  summary: string;
  version: number;
}

interface GlobalSearchSource {
  id: string;
  site: string;
  title: string;
  filename: string;
  language: string;
  version: number;
}

interface GlobalSearchVault {
  id: string;
  site: string;
  kind: string;
  label: string;
  account: string;
  card_info?: {
    masked_number?: string;
    last4?: string;
    brand?: string;
  };
}

interface GlobalSearchMail {
  email: string;
  source: string;
  kind: string;
  label: string;
  status: string;
}

interface GlobalSearchResponse {
  query?: string;
  runs?: GlobalSearchRun[];
  documents?: GlobalSearchDoc[];
  sources?: GlobalSearchSource[];
  vault?: GlobalSearchVault[];
  mail?: GlobalSearchMail[];
}

const EMPTY_SEARCH: Required<Omit<GlobalSearchResponse, "query">> = {
  runs: [],
  documents: [],
  sources: [],
  vault: [],
  mail: [],
};

const GROUP_CLS =
  "[&_[cmdk-group-heading]]:px-2 [&_[cmdk-group-heading]]:py-1 [&_[cmdk-group-heading]]:text-[9.5px] [&_[cmdk-group-heading]]:uppercase [&_[cmdk-group-heading]]:tracking-[.05em] [&_[cmdk-group-heading]]:text-tx3";

export function CommandPalette() {
  const locale = useLocaleKey();
  const open = useUi((s) => s.paletteOpen);
  const setOpen = useUi((s) => s.setPaletteOpen);
  const setView = useUi((s) => s.setView);
  const openRun = useUi((s) => s.openRun);
  const openDocument = useUi((s) => s.openDocument);
  const openSource = useUi((s) => s.openSource);
  const openVaultEntry = useUi((s) => s.openVaultEntry);
  const toggleTheme = useUi((s) => s.toggleTheme);
  const setStageOpen = useUi((s) => s.setStageOpen);
  const activeRunId = useUi((s) => s.activeRunId);
  const activeRunStatus = useEvents((s) => (activeRunId ? s.byRun[activeRunId]?.status ?? "idle" : "idle"));
  const activeRunCompacting = useEvents((s) => Boolean(activeRunId && s.byRun[activeRunId]?.compacting));
  const compactBusy =
    activeRunCompacting || activeRunStatus === "running" || activeRunStatus === "waiting_for_human";
  const [query, setQuery] = useState("");
  const [searching, setSearching] = useState(false);
  const [resultsQuery, setResultsQuery] = useState("");
  const [results, setResults] = useState(EMPTY_SEARCH);
  const [selectedValue, setSelectedValue] = useState("");

  const trimmedQuery = query.trim();
  const qLower = trimmedQuery.toLowerCase();

  useEffect(() => {
    if (!open) {
      setQuery("");
      setResultsQuery("");
      setResults(EMPTY_SEARCH);
      setSearching(false);
      setSelectedValue("");
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    if (!trimmedQuery) {
      setResultsQuery("");
      setResults(EMPTY_SEARCH);
      setSearching(false);
      return;
    }
    const controller = new AbortController();
    setSearching(true);
    const id = window.setTimeout(() => {
      get<GlobalSearchResponse>(`/api/search?q=${encodeURIComponent(trimmedQuery)}&limit=6`, controller.signal)
        .then((d) => {
          if (controller.signal.aborted) return;
          setResultsQuery(trimmedQuery);
          setResults({
            runs: Array.isArray(d.runs) ? d.runs : [],
            documents: Array.isArray(d.documents) ? d.documents : [],
            sources: Array.isArray(d.sources) ? d.sources : [],
            vault: Array.isArray(d.vault) ? d.vault : [],
            mail: Array.isArray(d.mail) ? d.mail : [],
          });
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          setResultsQuery(trimmedQuery);
          setResults(EMPTY_SEARCH);
        })
        .finally(() => {
          if (!controller.signal.aborted) setSearching(false);
        });
    }, 180);
    return () => {
      controller.abort();
      window.clearTimeout(id);
    };
  }, [trimmedQuery, open]);

  const checkUpdate = async () => {
    try {
      const data = await (await import("@/lib/api")).post<{ latest_version?: string; update_available?: boolean }>(
        "/api/system/app/check-update"
      );
      toast(data.update_available ? tr("发现新版本 {0}", data.latest_version ?? "") : tr("已是最新版本"));
    } catch {
      toast(tr("检查更新失败"), true);
    }
  };

  const staticActions = useMemo(
    () => [
      { id: "new-run", icon: Plus, label: tr("新建任务"), hint: "⌘N", keywords: "new task run", onSelect: () => openRun("") },
      { id: "theme", icon: SunMoon, label: tr("切换主题"), hint: "⌘J", keywords: "dark light theme", onSelect: () => toggleTheme() },
      { id: "lang", icon: Languages, label: bilingual("切换到 English", "Switch to 简体中文"), keywords: "language locale english chinese", onSelect: () => toggleLocale() },
      {
        id: "find",
        icon: Search,
        label: tr("会话内查找"),
        hint: "⌘F",
        keywords: "find in chat search",
        onSelect: () => {
          setView("chat");
          useUi.getState().setFindPane("main");
        },
      },
      {
        id: "toggle-rail",
        icon: PanelLeft,
        label: bilingual("显示/隐藏导航栏", "Toggle navigation rail"),
        keywords: "rail sidebar nav navigation 导航栏 侧栏",
        onSelect: () => {
          useUi.getState().toggleRail();
        },
      },
      {
        id: "toggle-rail-expanded",
        icon: PanelLeftOpen,
        label: bilingual("展开/收起导航栏文字", "Expand/collapse rail labels"),
        keywords: "rail expand labels sidebar 导航栏 展开 文字 菜单",
        onSelect: () => {
          useUi.getState().toggleRailExpanded();
        },
      },
      ...THEME_PRESETS.map((preset) => ({
        id: `theme-preset-${preset.id}`,
        icon: Palette,
        label: `${bilingual("切换配色", "Theme")} · ${locale === "en" ? preset.nameEn : preset.nameZh}`,
        hint: preset.polarity === "dark" ? bilingual("深色", "Dark") : bilingual("浅色", "Light"),
        keywords: `theme preset color appearance ${preset.id} ${preset.nameZh} ${preset.nameEn.toLowerCase()} 主题 配色`,
        onSelect: () => {
          useUi.getState().setThemePreset(preset.id);
        },
      })),
      {
        id: "toggle-inspector",
        icon: PanelRight,
        label: tr("展开/收起执行检查器"),
        hint: "⌘.",
        keywords: "inspector panel evidence diagnostics 检查器 执行记录",
        onSelect: () => {
          setView("chat");
          useUi.getState().toggleInspectorAdaptive();
        },
      },
      { id: "stage", icon: MonitorPlay, label: tr("打开内置浏览器"), keywords: "实时画面 内置浏览器 browser live stage", onSelect: () => setStageOpen(true) },
      {
        id: "stage-dual-dock",
        icon: Rows2,
        label: bilingual("切换工作台双屏联动（浏览器 + 检查器）", "Toggle dual dock (Browser + Inspector)"),
        keywords: "dual dock split browser inspector 双屏 联动 浏览器 检查器",
        onSelect: () => {
          setView("chat");
          useUi.getState().toggleStageDualMode();
        },
      },
      {
        id: "settings-providers",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("模型配置")}`,
        keywords: "settings providers llm model api key 模型 供应商",
        onSelect: () => { useUi.getState().setSettingsTab("providers"); setView("settings"); },
      },
      {
        id: "settings-proxies",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("代理配置")}`,
        keywords: "settings proxies socks http 代理",
        onSelect: () => { useUi.getState().setSettingsTab("proxies"); setView("settings"); },
      },
      {
        id: "settings-watchdog",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("系统看门狗")}`,
        keywords: "settings watchdog security redact 看门狗 安全",
        onSelect: () => { useUi.getState().setSettingsTab("watchdog"); setView("settings"); },
      },
      {
        id: "settings-notifications",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("推送通知")}`,
        keywords: "settings notifications feishu lark webhook 通知 飞书",
        onSelect: () => { useUi.getState().setSettingsTab("notifications"); setView("settings"); },
      },
      {
        id: "settings-runtimes",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("运行环境")}`,
        keywords: "settings runtimes camoucat chrome rea update 版本 环境 更新",
        onSelect: () => { useUi.getState().setSettingsTab("runtimes"); setView("settings"); },
      },
      {
        id: "settings-resources",
        icon: Activity,
        label: bilingual("打开资源监控", "Open Resource Monitor"),
        keywords: "settings resources leaks monitor vnc browser proxy 内存 泄漏 资源 监控 回收",
        onSelect: () => { useUi.getState().openResourcesCenter(); },
      },
      {
        id: "resources-reclaim-preview",
        icon: Activity,
        label: bilingual("资源监控：生成回收预览", "Resources: Generate Reclaim Preview"),
        keywords: "resources reclaim preview cleanup dry run 资源 回收 预览 清理",
        onSelect: () => { useUi.getState().openResourcesCenter({ autoPreview: true }); },
      },
      {
        id: "settings-account",
        icon: Settings,
        label: `${tr("系统设置")} · ${tr("账户安全")}`,
        keywords: "settings account password backup 备份 账户 密码",
        onSelect: () => { useUi.getState().setSettingsTab("account"); setView("settings"); },
      },
      {
        id: "settings-appearance",
        icon: SunMoon,
        label: `${tr("系统设置")} · ${bilingual("外观主题", "Appearance")}`,
        keywords: "settings theme preset appearance color 主题 配色 外观",
        onSelect: () => { useUi.getState().setSettingsTab("tokens"); setView("settings"); },
      },
      ...(activeRunId
        ? [
            {
              id: "compact-context",
              icon: Minimize2,
              label: tr("压缩当前会话上下文"),
              hint: activeRunCompacting
                ? tr("压缩中…")
                : activeRunStatus === "running" || activeRunStatus === "waiting_for_human"
                  ? tr("执行中")
                  : undefined,
              disabled: compactBusy,
              keywords: "compact compress context summarize 压缩 上下文",
              onSelect: () => {
                if (compactBusy) return;
                setView("chat");
                void useEvents.getState().compactContext(activeRunId);
              },
            },
          ]
        : []),
      { id: "update", icon: RefreshCw, label: tr("检查版本更新"), keywords: "check update version", onSelect: () => void checkUpdate() },
    ],
    [activeRunCompacting, activeRunId, activeRunStatus, compactBusy, locale, openRun, setStageOpen, setView, toggleTheme],
  );

  const matchedActions = useMemo(() => {
    if (!qLower) return staticActions;
    return staticActions.filter(
      (a) => a.label.toLowerCase().includes(qLower) || a.keywords.includes(qLower),
    );
  }, [qLower, staticActions]);

  const matchedViews = useMemo(() => {
    if (!qLower) return viewNames;
    return viewNames.filter(
      (name) => name.includes(qLower) || views[name].label().toLowerCase().includes(qLower),
    );
  }, [locale, qLower]);

  const freshRemote = Boolean(trimmedQuery && resultsQuery === trimmedQuery);
  const isPendingRemote = Boolean(trimmedQuery && (searching || !freshRemote));
  const visibleResults = freshRemote ? results : EMPTY_SEARCH;

  const firstVisibleValue = useMemo(() => {
    if (freshRemote) {
      if (visibleResults.runs[0]) return `run-${visibleResults.runs[0].id}`;
      if (visibleResults.documents[0]) return `doc-${visibleResults.documents[0].id}`;
      if (visibleResults.sources[0]) return `src-${visibleResults.sources[0].id}`;
      if (visibleResults.vault[0]) return `vault-${visibleResults.vault[0].id}`;
    }
    const firstEnabledAction = matchedActions.find((a) => !("disabled" in a && a.disabled));
    if (firstEnabledAction) return firstEnabledAction.id;
    if (matchedViews[0]) return `view-${matchedViews[0]}`;
    return "";
  }, [freshRemote, visibleResults, matchedActions, matchedViews]);

  useEffect(() => {
    if (!open) return;
    setSelectedValue(firstVisibleValue);
  }, [open, firstVisibleValue, trimmedQuery]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, setOpen]);

  if (!open) return null;

  const run = (fn: () => void) => {
    setOpen(false);
    fn();
  };

  const hasRemoteResults =
    visibleResults.runs.length > 0 ||
    visibleResults.documents.length > 0 ||
    visibleResults.sources.length > 0 ||
    visibleResults.vault.length > 0 ||
    visibleResults.mail.length > 0;

  return createPortal(
    <div
      className="fixed inset-0 z-[75] grid place-items-start justify-center bg-[var(--backdrop)] pt-[12vh] backdrop-blur-[3px]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) setOpen(false);
      }}
    >
      <Command
        label={tr("命令面板")}
        value={selectedValue}
        onValueChange={setSelectedValue}
        shouldFilter={false}
        className="jh-surface-raised w-[min(560px,92vw)] overflow-hidden rounded-[13px]"
      >
        <div className="flex items-center gap-2 border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)]/65 px-3 py-2.5">
          <Search size={14} strokeWidth={1.7} className="shrink-0 text-tx3" />
          <Command.Input
            autoFocus
            value={query}
            onValueChange={setQuery}
            placeholder={tr("搜索命令、会话、文档、源码或保险库…")}
            className="min-h-6 max-sm:min-h-8 w-full min-w-0 bg-transparent text-[12.5px] text-tx outline-none placeholder:text-tx3"
          />
          {isPendingRemote && (
            <span className="shrink-0 font-mono text-[10px] text-tx3">{tr("搜索中…")}</span>
          )}
          <button
            type="button"
            onClick={() => setOpen(false)}
            className="whitespace-nowrap rounded border border-line-strong bg-[var(--jh-elevated)] px-1.5 py-0.5 font-mono text-[10px] text-tx3 hover:text-tx"
          >
            Esc
          </button>
        </div>
        <Command.List className="max-h-[64vh] overflow-auto p-1.5">
          {!isPendingRemote && !hasRemoteResults && matchedActions.length === 0 && matchedViews.length === 0 && (
            <div className="px-3 py-6 text-center text-[11px] text-tx3">{tr("没有匹配结果")}</div>
          )}

          {freshRemote && visibleResults.runs.length > 0 && (
            <Command.Group heading={tr("会话")} className={GROUP_CLS} data-palette-group="runs">
              {visibleResults.runs.map((r) => (
                <Item
                  key={`run-${r.id}`}
                  value={`run-${r.id}`}
                  icon={MessagesSquare}
                  label={r.title || tr("未命名任务")}
                  hint={r.id.slice(0, 12)}
                  onSelect={() => run(() => openRun(r.id))}
                />
              ))}
            </Command.Group>
          )}

          {freshRemote && visibleResults.documents.length > 0 && (
            <Command.Group heading={tr("研究文档")} className={GROUP_CLS} data-palette-group="documents">
              {visibleResults.documents.map((d) => (
                <Item
                  key={`doc-${d.id}`}
                  value={`doc-${d.id}`}
                  icon={FileText}
                  label={d.title || d.id}
                  hint={[d.site, `v${d.version}`].filter(Boolean).join(" · ")}
                  onSelect={() => run(() => openDocument(d.id))}
                />
              ))}
            </Command.Group>
          )}

          {freshRemote && visibleResults.sources.length > 0 && (
            <Command.Group heading={tr("源码脚本")} className={GROUP_CLS} data-palette-group="sources">
              {visibleResults.sources.map((s) => (
                <Item
                  key={`src-${s.id}`}
                  value={`src-${s.id}`}
                  icon={Code2}
                  label={s.title || s.filename || s.id}
                  hint={[s.filename, s.site].filter(Boolean).join(" · ")}
                  onSelect={() => run(() => openSource(s.id))}
                />
              ))}
            </Command.Group>
          )}

          {freshRemote && visibleResults.vault.length > 0 && (
            <Command.Group heading={tr("密钥保险库")} className={GROUP_CLS} data-palette-group="vault">
              {visibleResults.vault.map((v) => (
                <Item
                  key={`vault-${v.id}`}
                  value={`vault-${v.id}`}
                  icon={KeyRound}
                  label={v.label || v.site || v.id}
                  hint={[v.card_info?.masked_number || v.account, v.site].filter(Boolean).join(" · ")}
                  onSelect={() => run(() => openVaultEntry({ id: v.id, site: v.site, label: v.label }))}
                />
              ))}
            </Command.Group>
          )}

          {freshRemote && visibleResults.mail.length > 0 && (
            <Command.Group heading={tr("邮箱管理")} className={GROUP_CLS} data-palette-group="mail">
              {visibleResults.mail.map((m) => (
                <Item
                  key={`mail-${m.email}`}
                  value={`mail-${m.email}`}
                  icon={Mail}
                  label={m.email}
                  hint={[m.source || m.kind, m.label].filter(Boolean).join(" · ")}
                  onSelect={() => run(() => setView("mail"))}
                />
              ))}
            </Command.Group>
          )}

          {matchedActions.length > 0 && (
            <Command.Group heading={tr("操作")} className={GROUP_CLS}>
              {matchedActions.map((a) => (
                <Item
                  key={a.id}
                  value={a.id}
                  icon={a.icon}
                  label={a.label}
                  hint={a.hint}
                  disabled={"disabled" in a && Boolean(a.disabled)}
                  onSelect={() => {
                    if ("disabled" in a && a.disabled) return;
                    run(a.onSelect);
                  }}
                />
              ))}
            </Command.Group>
          )}

          {matchedViews.length > 0 && (
            <Command.Group heading={tr("前往")} className={GROUP_CLS}>
              {matchedViews.map((name) => (
                <Item
                  key={`view-${name}`}
                  value={`view-${name}`}
                  icon={views[name].icon}
                  label={views[name].label()}
                  onSelect={() => run(() => setView(name))}
                />
              ))}
            </Command.Group>
          )}
        </Command.List>
      </Command>
    </div>,
    document.body
  );
}

function Item({
  icon: Icon,
  label,
  hint,
  value,
  disabled = false,
  onSelect,
}: {
  icon: LucideIcon;
  label: string;
  hint?: string;
  value?: string;
  disabled?: boolean;
  onSelect: () => void;
}) {
  return (
    <Command.Item
      value={value ?? label}
      disabled={disabled}
      onSelect={onSelect}
      className="flex h-8 cursor-pointer items-center gap-2 whitespace-nowrap rounded-[7px] px-2 text-[11.5px] text-tx2 data-[disabled=true]:cursor-not-allowed data-[disabled=true]:opacity-45 data-[selected=true]:bg-[var(--jh-brand-soft)] data-[selected=true]:text-[var(--jh-tx-1)] data-[selected=true]:shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
    >
      <Icon size={13} strokeWidth={1.7} className="shrink-0 text-tx3" />
      <span className="flex-1 truncate">{label}</span>
      {hint && <span className="max-w-[200px] truncate font-mono text-[10px] text-tx3">{hint}</span>}
    </Command.Item>
  );
}

import { tr } from "@/i18n";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { LanguageToggle } from "@/components/ui/LanguageToggle";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/Popover";
import { Tooltip } from "@/components/ui/Tooltip";
import { useState } from "react";
import { motion } from "motion/react";
import {
  Activity,
  Check,
  Command,
  Ellipsis,
  LogOut,
  Moon,
  Palette,
  PanelLeftClose,
  PanelLeftOpen,
  Sun,
} from "lucide-react";
import { useUi, type ViewName } from "@/stores/ui";
import { getResourceRailBadgeState, useSystemStatusStore } from "@/stores/systemStatus";
import { clearAllPersistedDrafts } from "@/stores/drafts";
import { post } from "@/lib/api";
import { THEME_PRESETS } from "@/styles/themes";
import { useMediaQuery } from "./useHotkeysBridge";
import { useUpdate } from "@/stores/update";
import { viewNames, views } from "./navigation";

const MOBILE_PRIMARY: ViewName[] = ["home", "chat", "space", "docs"];
const RAIL_GROUP_OF: Record<ViewName, number> = {
  home: 0,
  chat: 0,
  space: 0,
  vault: 1,
  docs: 1,
  sources: 1,
  review: 1,
  mail: 2,
  settings: 2,
};
const RAIL_GROUP_LABELS = [
  () => bilingual("任务", "Tasks"),
  () => bilingual("资产", "Assets"),
  () => bilingual("系统", "System"),
];
const RAIL_GROUPS: ViewName[][] = [0, 1, 2].map((group) =>
  (Object.keys(RAIL_GROUP_OF) as ViewName[]).filter((name) => RAIL_GROUP_OF[name] === group),
);

export function Rail() {
  const locale = useLocaleKey();
  const view = useUi((s) => s.view);
  const settingsTab = useUi((s) => s.settingsTab);
  const theme = useUi((s) => s.theme);
  const themePreset = useUi((s) => s.themePreset);
  const railExpanded = useUi((s) => s.railExpanded);
  const setView = useUi((s) => s.setView);
  const openResourcesCenter = useUi((s) => s.openResourcesCenter);
  const toggleTheme = useUi((s) => s.toggleTheme);
  const setThemePreset = useUi((s) => s.setThemePreset);
  const setPaletteOpen = useUi((s) => s.setPaletteOpen);
  const toggleRail = useUi((s) => s.toggleRail);
  const toggleRailExpanded = useUi((s) => s.toggleRailExpanded);
  const [moreOpen, setMoreOpen] = useState(false);
  const [themeOpen, setThemeOpen] = useState(false);
  const pending = useSystemStatusStore((s) => s.pendingProposals);
  const sysStatus = useSystemStatusStore((s) => s.status);
  const resourceBadge = getResourceRailBadgeState(sysStatus);
  const compact = useMediaQuery("(max-width: 980px)");
  const updateAvailable = useUpdate((s) => s.available);
  const resourcesActive = view === "settings" && settingsTab === "resources";

  const logout = async () => {
    clearAllPersistedDrafts();
    try {
      window.sessionStorage?.removeItem("jh.msgqueue.v1");
    } catch {
      /* ignore storage errors */
    }
    try {
      await post("/api/auth/logout");
    } catch {
      /* 即使失败也回登录页 */
    }
    location.replace("/login");
  };

  if (compact) {
    const moreActive = !MOBILE_PRIMARY.includes(view);
    return (
      <nav
        aria-label={tr("主导航")}
        className="relative z-30 flex items-center justify-around border-t border-line bg-panel pb-[env(safe-area-inset-bottom)]"
        style={{ gridColumn: "1 / -1" }}
      >
        {MOBILE_PRIMARY.map((name) => (
          <NavButton key={name} name={name} active={view === name} onClick={() => setView(name)} badge={0} bottom />
        ))}
        <button
          type="button"
          aria-label={updateAvailable ? tr("更多（有新版本）") : tr("更多")}
          aria-expanded={moreOpen}
          aria-current={moreActive ? "page" : undefined}
          title={updateAvailable ? tr("更多 · 有新版本可更新") : tr("更多")}
          className={`relative grid h-12 min-w-0 flex-1 place-items-center rounded-lg ${moreActive ? "bg-accent/13 text-accent" : "text-tx3"}`}
          onClick={() => setMoreOpen((open) => !open)}
        >
          {moreActive && <span className="absolute inset-x-3 top-0 h-[2px] rounded-b-sm bg-accent" />}
          <span className="flex flex-col items-center gap-0.5">
            <Ellipsis size={18} strokeWidth={1.7} />
            <span className="text-[10px] leading-none">{tr("更多")}</span>
          </span>
          {pending > 0 && (
            <span
              aria-label={tr("{0} 条待审核", pending)}
              className="absolute right-1.5 top-1 grid h-[15px] min-w-[15px] place-items-center rounded-full bg-amber px-1 font-mono text-[9px] font-semibold leading-none text-[color:var(--amber-fg)] ring-2 ring-panel"
            >
              {pending > 99 ? "99+" : pending}
            </span>
          )}
          {(updateAvailable || resourceBadge.state !== "healthy") && pending <= 0 && (
            <span
              className={`absolute right-2 top-2 h-[6px] w-[6px] rounded-full ring-2 ring-panel ${
                resourceBadge.state === "leaks" && !updateAvailable ? "bg-amber" : "bg-danger"
              }`}
            />
          )}
        </button>
        {moreOpen && (
          <>
            <button
              type="button"
              aria-label={tr("关闭导航菜单")}
              className="fixed inset-0 z-40 bg-[var(--backdrop)]"
              onClick={() => setMoreOpen(false)}
            />
            <div className="fixed inset-x-2 bottom-[calc(58px+env(safe-area-inset-bottom)+8px)] z-50 grid max-h-[calc(100dvh-80px-env(safe-area-inset-bottom))] grid-cols-2 gap-1 overflow-y-auto rounded-xl border border-line-strong bg-[var(--jh-popover)] p-2 shadow-[var(--shadow-overlay)]">
              {viewNames.filter((name) => !MOBILE_PRIMARY.includes(name)).map((name) => (
                <NavButton
                  key={name}
                  name={name}
                  active={name === "settings" ? view === "settings" && !resourcesActive : view === name}
                  onClick={() => {
                    if (name === "settings" && resourcesActive) useUi.getState().setSettingsTab("providers");
                    setView(name);
                    setMoreOpen(false);
                  }}
                  badge={name === "review" ? pending : 0}
                  dot={name === "settings" && updateAvailable}
                  wide
                />
              ))}
              <button
                type="button"
                aria-current={resourcesActive ? "page" : undefined}
                className={`relative flex h-11 items-center gap-2 rounded-lg px-3 text-left text-[12px] ${
                  resourcesActive
                    ? "bg-[var(--jh-brand-soft)] font-medium text-[var(--jh-brand)]"
                    : "text-tx2 hover:bg-accent/8 hover:text-tx"
                }`}
                onClick={() => {
                  openResourcesCenter();
                  setMoreOpen(false);
                }}
              >
                <Activity size={16} strokeWidth={1.7} />
                <span className="min-w-0 flex-1 truncate">{bilingual("资源监控", "Resources")}</span>
                {resourceBadge.state === "error" && (
                  <span className="h-2 w-2 rounded-full bg-[var(--jh-rose)]" aria-label={bilingual("资源巡检异常", "Resource probe error")} />
                )}
                {resourceBadge.state === "leaks" && (
                  <span className="grid h-4 min-w-4 place-items-center rounded-full bg-[var(--jh-amber)] px-1 font-mono text-[9.5px] font-bold text-[color:var(--jh-amber-fg)]">
                    {resourceBadge.count > 99 ? "99+" : resourceBadge.count}
                  </span>
                )}
              </button>
              <button
                type="button"
                className="flex h-11 items-center gap-2 rounded-lg px-3 text-left text-[12px] text-tx3 hover:bg-accent/8 hover:text-tx"
                onClick={() => {
                  toggleTheme();
                  setMoreOpen(false);
                }}
              >
                {theme === "dark" ? <Sun size={16} strokeWidth={1.7} /> : <Moon size={16} strokeWidth={1.7} />}
                {tr("切换主题")}
              </button>
              <LanguageToggle variant="menu" onSelect={() => setMoreOpen(false)} />
              <button
                type="button"
                className="col-span-2 flex h-11 items-center justify-center gap-2 rounded-lg border-t border-line px-3 text-[12px] text-tx3 hover:bg-danger/8 hover:text-danger"
                onClick={() => {
                  void logout();
                  setMoreOpen(false);
                }}
              >
                <LogOut size={16} strokeWidth={1.7} />
                {tr("退出登录")}
              </button>
            </div>
          </>
        )}
      </nav>
    );
  }

  return (
    <nav
      aria-label={tr("主导航")}
      data-rail-expanded={railExpanded ? "1" : "0"}
      className={`flex min-h-0 select-none flex-col gap-0.5 overflow-y-auto border-r border-[var(--jh-line)] bg-[var(--jh-rail)] py-2.5 [&>*:not(.flex-1)]:shrink-0 ${
        railExpanded ? "items-stretch px-2" : "items-center"
      }`}
    >
      {/* Brand header */}
      <div className={`mb-2.5 flex items-center ${railExpanded ? "justify-between gap-2 px-1" : "justify-center"}`}>
        <Tooltip content={tr("翩若惊鸿")} side="right" disabled={railExpanded}>
          <button
            type="button"
            onClick={() => setView("home")}
            className={`flex items-center gap-2.5 rounded-[9px] text-left transition-opacity hover:opacity-90 ${
              railExpanded ? "min-w-0 flex-1" : "grid h-[36px] w-[36px] place-items-center"
            }`}
            aria-label={tr("翩若惊鸿")}
          >
            {/* 品牌图标沿用 public/logo.svg（振翅天鹅），不要改成通用盾牌。 */}
            <img
              src={`${import.meta.env.BASE_URL}logo.svg`}
              alt={tr("翩若惊鸿")}
              width={railExpanded ? 30 : 36}
              height={railExpanded ? 30 : 36}
              className="shrink-0 rounded-[9px]"
            />
            {railExpanded && (
              <span className="min-w-0 truncate text-[12.5px] font-semibold tracking-tight text-tx">
                {tr("翩若惊鸿")}
              </span>
            )}
          </button>
        </Tooltip>
        {railExpanded && (
          <Tooltip content={bilingual("收起文字菜单", "Collapse to icons")} side="right">
            <button
              type="button"
              aria-label={bilingual("收起文字菜单", "Collapse to icons")}
              onClick={toggleRailExpanded}
              className="grid h-7 w-7 shrink-0 place-items-center rounded-[7px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
            >
              <PanelLeftClose size={15} strokeWidth={1.7} />
            </button>
          </Tooltip>
        )}
      </div>

      {/* Grouped Navigation */}
      <div
        className={`mt-0.5 flex w-full flex-1 flex-col gap-2.5 overflow-x-hidden overflow-y-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden ${
          railExpanded ? "items-stretch" : "items-center"
        }`}
      >
        {RAIL_GROUPS.map((group, groupIndex) => (
          <div
            key={group[0]}
            className={`flex w-full shrink-0 flex-col gap-1 ${railExpanded ? "items-stretch" : "items-center"}`}
          >
            {groupIndex > 0 && !railExpanded && <span aria-hidden className="mb-0.5 h-px w-5 bg-[var(--jh-line-strong)]" />}
            {railExpanded && (
              <div className="px-2 pb-0.5 pt-0.5 text-[10px] font-medium tracking-wide text-[var(--jh-tx-3)]">
                {RAIL_GROUP_LABELS[groupIndex]()}
              </div>
            )}
            {group.map((name) => (
              <NavButton
                key={name}
                name={name}
                active={name === "settings" ? view === "settings" && !resourcesActive : view === name}
                onClick={() => {
                  if (name === "settings" && resourcesActive) useUi.getState().setSettingsTab("providers");
                  setView(name);
                }}
                badge={name === "review" ? pending : 0}
                dot={name === "settings" && updateAvailable}
                expanded={railExpanded}
              />
            ))}
            {groupIndex === 2 && (
              <ResourcesRailButton
                active={resourcesActive}
                expanded={railExpanded}
                badge={resourceBadge}
                onClick={() => openResourcesCenter()}
              />
            )}
          </div>
        ))}
      </div>

      <span aria-hidden className={`my-1 h-px bg-[var(--jh-line-strong)] ${railExpanded ? "w-full" : "w-5"}`} />

      {/* Footer Actions */}
      <div className={`flex flex-col gap-0.5 ${railExpanded ? "w-full items-stretch" : "items-center"}`}>
        <Tooltip content={tr("命令面板 ⌘K")} side="right" disabled={railExpanded}>
          <button
            type="button"
            aria-label={tr("命令面板")}
            onClick={() => setPaletteOpen(true)}
            className={railFooterBtnCls(railExpanded)}
          >
            <Command size={16} strokeWidth={1.7} className="shrink-0" />
            {railExpanded && (
              <>
                <span className="min-w-0 flex-1 truncate text-left">{tr("命令面板")}</span>
                <span className="font-mono text-[10px] text-[var(--jh-tx-3)]">⌘K</span>
              </>
            )}
          </button>
        </Tooltip>

        {/* Live 6-Theme Preset Switcher Popover */}
        <Popover open={themeOpen} onOpenChange={setThemeOpen}>
          <Tooltip content={bilingual("配色主题 (⌘J)", "Theme presets (⌘J)")} side="right" disabled={railExpanded || themeOpen}>
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label={tr("切换主题 ⌘J")}
                data-theme-preset-trigger
                className={railFooterBtnCls(railExpanded)}
              >
                {theme === "dark" ? (
                  <Sun size={16} strokeWidth={1.7} className="shrink-0" />
                ) : (
                  <Moon size={16} strokeWidth={1.7} className="shrink-0" />
                )}
                {railExpanded && (
                  <span className="min-w-0 flex-1 truncate text-left">
                    {bilingual("配色主题", "Theme")}
                  </span>
                )}
              </button>
            </PopoverTrigger>
          </Tooltip>
          <PopoverContent side="right" align="end" sideOffset={10} className="w-[236px] p-2">
            <div className="mb-1.5 flex items-center justify-between border-b border-[var(--jh-line)] px-1.5 pb-1.5 text-[11px]">
              <span className="flex items-center gap-1.5 font-medium text-tx">
                <Palette size={13} strokeWidth={1.7} className="text-accent" />
                {bilingual("配色主题", "Theme Presets")}
              </span>
              <button
                type="button"
                onClick={() => {
                  toggleTheme();
                }}
                className="rounded px-1.5 py-0.5 text-[10px] text-tx3 transition-colors hover:bg-[var(--jh-hover)] hover:text-tx"
              >
                {theme === "dark" ? bilingual("切浅色", "Light") : bilingual("切深色", "Dark")}
              </button>
            </div>
            <div className="flex flex-col gap-0.5" data-theme-preset-menu>
              {THEME_PRESETS.map((preset) => {
                const active = themePreset === preset.id;
                const label = locale === "en" ? preset.nameEn : preset.nameZh;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    data-theme-preset-option={preset.id}
                    aria-pressed={active}
                    onClick={() => {
                      setThemePreset(preset.id);
                      setThemeOpen(false);
                    }}
                    className={`flex w-full items-center gap-2 rounded-[7px] px-2 py-1.5 text-left text-[11.5px] transition-colors ${
                      active
                        ? "bg-[var(--jh-brand-soft)] font-medium text-[var(--jh-brand)]"
                        : "text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
                    }`}
                  >
                    <span className="flex shrink-0 -space-x-1">
                      <span
                        className="h-3.5 w-3.5 rounded-full border border-white/15"
                        style={{ backgroundColor: preset.preview.canvas }}
                      />
                      <span
                        className="h-3.5 w-3.5 rounded-full border border-white/15"
                        style={{ backgroundColor: preset.preview.brand }}
                      />
                    </span>
                    <span className="min-w-0 flex-1 truncate">{label}</span>
                    {active && <Check size={13} strokeWidth={2.2} className="shrink-0" />}
                  </button>
                );
              })}
            </div>
          </PopoverContent>
        </Popover>

        {!railExpanded ? (
          <>
            <LanguageToggle variant="rail" />
            <Tooltip content={bilingual("展开文字菜单", "Expand menu labels")} side="right">
              <button
                type="button"
                aria-label={bilingual("展开文字菜单", "Expand menu labels")}
                onClick={toggleRailExpanded}
                className={railFooterBtnCls(false)}
              >
                <PanelLeftOpen size={16} strokeWidth={1.7} />
              </button>
            </Tooltip>
          </>
        ) : (
          <div className="flex items-center justify-between gap-1 px-1 pt-0.5">
            <LanguageToggle variant="rail" />
            <Tooltip content={tr("隐藏导航栏")} side="right">
              <button
                type="button"
                aria-label={tr("隐藏导航栏")}
                onClick={toggleRail}
                className="grid h-8 w-8 place-items-center rounded-[8px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
              >
                <PanelLeftClose size={15} strokeWidth={1.7} />
              </button>
            </Tooltip>
          </div>
        )}

        <Tooltip content={tr("退出登录")} side="right" disabled={railExpanded}>
          <button
            type="button"
            aria-label={tr("退出登录")}
            onClick={logout}
            className={`${railFooterBtnCls(railExpanded)} hover:!bg-[var(--jh-rose-soft)] hover:!text-[var(--jh-rose)]`}
          >
            <LogOut size={16} strokeWidth={1.7} className="shrink-0" />
            {railExpanded && <span className="min-w-0 flex-1 truncate text-left">{tr("退出登录")}</span>}
          </button>
        </Tooltip>
      </div>
    </nav>
  );
}

function railFooterBtnCls(expanded: boolean) {
  return expanded
    ? "flex h-8 w-full items-center gap-2.5 rounded-[8px] px-2 text-[11.5px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
    : "grid h-8 w-9 place-items-center rounded-[8px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]";
}

function NavButton({
  name,
  active,
  onClick,
  badge,
  dot,
  wide = false,
  bottom = false,
  expanded = false,
}: {
  name: ViewName;
  active: boolean;
  onClick: () => void;
  badge: number;
  dot?: boolean;
  wide?: boolean;
  bottom?: boolean;
  expanded?: boolean;
}) {
  const Icon = views[name].icon;
  const label = views[name].label();
  const showDesktopTooltip = !wide && !bottom && !expanded;

  const btn = (
    <button
      type="button"
      aria-label={label}
      aria-current={active ? "page" : undefined}
      title={bottom || wide ? label : undefined}
      onClick={onClick}
      className={`relative shrink-0 whitespace-nowrap ${
        bottom
          ? "flex h-12 min-w-0 flex-1 flex-col items-center justify-center gap-0.5 text-[10px]"
          : wide
            ? "flex h-11 w-full items-center justify-start gap-2 px-3 text-[12px]"
            : expanded
              ? "flex h-[34px] w-full items-center justify-start gap-2.5 px-2.5 text-[12px]"
              : "grid h-9 w-9 place-items-center"
      } rounded-[9px] transition-colors ${
        active
          ? "text-[var(--jh-brand)]"
          : "text-[var(--jh-tx-2)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
      }`}
    >
      {active && !bottom && !wide && (
        <motion.span
          layoutId="jh-rail-active"
          transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
          className="pointer-events-none absolute inset-0 rounded-[9px] bg-[var(--jh-brand-soft)] shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
        />
      )}
      {active && (bottom || wide) && (
        <span className="pointer-events-none absolute inset-0 rounded-[9px] bg-[var(--jh-brand-soft)] shadow-[inset_0_0_0_1px_var(--jh-brand-line)]" />
      )}
      {active && (
        <span
          className={`pointer-events-none absolute z-10 rounded-sm bg-[var(--jh-brand)] ${
            bottom
              ? "inset-x-3 top-0 h-[2px]"
              : wide || expanded
                ? "left-0 top-2 h-4 w-[2.5px]"
                : "-left-[9px] top-2.5 h-4 w-[2.5px]"
          }`}
        />
      )}
      <Icon size={17} strokeWidth={1.7} className="relative z-10 shrink-0" />
      {(wide || bottom || expanded) && (
        <span
          className={
            wide || expanded
              ? "relative z-10 min-w-0 flex-1 truncate text-left font-medium"
              : "relative z-10 max-w-full truncate leading-none"
          }
        >
          {bottom && name === "docs" ? bilingual("文档", "Docs") : label}
        </span>
      )}
      {dot && (
        <span
          className={`absolute z-10 h-[6px] w-[6px] rounded-full bg-[var(--jh-rose)] ring-2 ${
            wide
              ? "right-2 top-2 ring-[var(--jh-popover)]"
              : expanded
                ? "right-2 top-2 ring-[var(--jh-rail)]"
                : "right-1 top-1 ring-[var(--jh-rail)]"
          }`}
          aria-label={tr("有新版本")}
        />
      )}
      {badge > 0 && (
        <span
          className={`z-10 grid h-4 min-w-4 place-items-center rounded-full bg-[var(--jh-amber)] px-1 font-mono text-[9.5px] font-bold tabular-nums text-[color:var(--jh-amber-fg)] shadow-sm ${
            expanded ? "relative shrink-0" : "absolute -right-0.5 -top-0.5"
          }`}
        >
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </button>
  );

  if (showDesktopTooltip) {
    return (
      <Tooltip content={label} side="right">
        {btn}
      </Tooltip>
    );
  }
  return btn;
}

function ResourcesRailButton({
  active,
  expanded,
  badge,
  onClick,
}: {
  active: boolean;
  expanded: boolean;
  badge: ReturnType<typeof getResourceRailBadgeState>;
  onClick: () => void;
}) {
  const label = bilingual("资源监控", "Resources");
  const tooltipText =
    badge.state === "error"
      ? bilingual("资源监控 · 探针异常", "Resources · Probe error")
      : badge.state === "leaks"
        ? bilingual(`资源监控 · 发现 ${badge.count} 项泄漏`, `Resources · ${badge.count} leaks`)
        : label;
  const btn = (
    <button
      type="button"
      data-rail-resources
      data-resource-badge-state={badge.state}
      aria-label={tooltipText}
      aria-current={active ? "page" : undefined}
      onClick={onClick}
      className={`relative shrink-0 whitespace-nowrap ${
        expanded
          ? "flex h-[34px] w-full items-center justify-start gap-2.5 px-2.5 text-[12px]"
          : "grid h-9 w-9 place-items-center"
      } rounded-[9px] transition-colors ${
        active
          ? "text-[var(--jh-brand)]"
          : "text-[var(--jh-tx-2)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
      }`}
    >
      {active && (
        <motion.span
          layoutId="jh-rail-active"
          transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
          className="pointer-events-none absolute inset-0 rounded-[9px] bg-[var(--jh-brand-soft)] shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
        />
      )}
      {active && (
        <span
          className={`pointer-events-none absolute z-10 rounded-sm bg-[var(--jh-brand)] ${
            expanded ? "left-0 top-2 h-4 w-[2.5px]" : "-left-[9px] top-2.5 h-4 w-[2.5px]"
          }`}
        />
      )}
      <Activity size={17} strokeWidth={1.7} className="relative z-10 shrink-0" />
      {expanded && (
        <span className="relative z-10 min-w-0 flex-1 truncate text-left font-medium">{label}</span>
      )}
      {badge.state === "error" && (
        <span
          aria-label={bilingual("资源巡检异常", "Resource probe error")}
          className={`z-10 h-[7px] w-[7px] rounded-full bg-[var(--jh-rose)] ring-2 ring-[var(--jh-rail)] ${
            expanded ? "relative shrink-0" : "absolute right-1 top-1"
          }`}
        />
      )}
      {badge.state === "leaks" && (
        <span
          aria-label={bilingual(`发现 ${badge.count} 项资源泄漏`, `${badge.count} resource leaks`)}
          className={`z-10 grid h-4 min-w-4 place-items-center rounded-full bg-[var(--jh-amber)] px-1 font-mono text-[9.5px] font-bold tabular-nums text-[color:var(--jh-amber-fg)] shadow-sm ${
            expanded ? "relative shrink-0" : "absolute -right-0.5 -top-0.5"
          }`}
        >
          {badge.count > 99 ? "99+" : badge.count}
        </span>
      )}
    </button>
  );
  if (!expanded) {
    return (
      <Tooltip content={tooltipText} side="right">
        {btn}
      </Tooltip>
    );
  }
  return btn;
}

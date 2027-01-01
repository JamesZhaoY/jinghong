import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { Suspense, useEffect, useMemo } from "react";
import { motion } from "motion/react";
import { Activity, Bell, BookOpenCheck, KeyRound, Network, Package, Palette, ScrollText, Shield, ShieldCheck } from "lucide-react";
import { lazyRetry } from "@/lib/lazyRetry";
import { useUi } from "@/stores/ui";
import { getResourceRailBadgeState, useSystemStatusStore } from "@/stores/systemStatus";
import { useTopbarSlot } from "@/shell/topbarSlot";

const ProvidersTab = lazyRetry(() => import("./ProvidersTab").then((m) => ({ default: m.ProvidersTab })));
const ProxiesTab = lazyRetry(() => import("./ProxiesTab").then((m) => ({ default: m.ProxiesTab })));
const RuntimesTab = lazyRetry(() => import("./RuntimesTab").then((m) => ({ default: m.RuntimesTab })));
const ResourcesTab = lazyRetry(() => import("./ResourcesTab").then((m) => ({ default: m.ResourcesTab })));
const NotificationsTab = lazyRetry(() => import("./NotificationsTab").then((m) => ({ default: m.NotificationsTab })));
const WatchdogTab = lazyRetry(() => import("./WatchdogTab").then((m) => ({ default: m.WatchdogTab })));
const AuditTab = lazyRetry(() => import("./AuditTab").then((m) => ({ default: m.AuditTab })));
const AccountTab = lazyRetry(() => import("./AccountTab").then((m) => ({ default: m.AccountTab })));
const SkillsTab = lazyRetry(() => import("@/knowledge/SkillsTab").then((m) => ({ default: m.SkillsTab })));
const TokensTab = lazyRetry(() => import("./TokensTab").then((m) => ({ default: m.TokensTab })));

type SettingsTab = ReturnType<typeof useUi.getState>["settingsTab"];

const TABS: Array<{ value: SettingsTab; label: string; icon: typeof KeyRound }> = [
  { value: "providers", get label() { return tr("模型配置"); }, icon: KeyRound },
  { value: "skills", get label() { return bilingual("技能库", "Skills"); }, icon: BookOpenCheck },
  { value: "proxies", get label() { return tr("代理配置"); }, icon: Network },
  { value: "runtimes", get label() { return tr("运行环境"); }, icon: Package },
  { value: "resources", get label() { return bilingual("资源监控", "Resources"); }, icon: Activity },
  { value: "notifications", get label() { return tr("推送通知"); }, icon: Bell },
  { value: "watchdog", get label() { return tr("系统看门狗"); }, icon: Shield },
  { value: "audit", get label() { return tr("审计日志"); }, icon: ScrollText },
  { value: "account", get label() { return tr("账户安全"); }, icon: ShieldCheck },
];

export function SettingsView() {
  const tab = useUi((state) => state.settingsTab);
  const setTab = useUi((state) => state.setSettingsTab);
  const status = useSystemStatusStore((state) => state.status);
  const version = status.version;
  const resourceBadge = getResourceRailBadgeState(status);

  useEffect(() => {
    if (!version) void useSystemStatusStore.getState().refreshStatus();
  }, [version]);

  const topbarActions = useMemo(
    () =>
      version ? (
        <span className="whitespace-nowrap font-mono text-[10.5px] tabular-nums text-tx3">
          v{version.replace(/^v/, "")}
        </span>
      ) : null,
    [version],
  );
  useTopbarSlot({ actions: topbarActions });

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[180px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[auto_minmax(0,1fr)]">
      <aside className="flex min-h-0 flex-col overflow-y-auto border-r border-[var(--jh-line)] bg-[var(--jh-sidebar)] p-2.5 max-[980px]:overflow-visible max-[980px]:border-b max-[980px]:border-r-0">
        <nav aria-label={tr("设置分区")} className="flex flex-col gap-0.5 max-[980px]:grid max-[980px]:grid-cols-2 max-[980px]:gap-1 sm:max-[980px]:flex sm:max-[980px]:flex-row sm:max-[980px]:flex-wrap">
          {TABS.map(({ value, label, icon: Icon }) => (
            <button
              key={value}
              type="button"
              onClick={() => setTab(value)}
              aria-current={tab === value ? "page" : undefined}
              className={`relative flex min-w-0 items-center gap-2 whitespace-nowrap rounded-[8px] px-2.5 py-2 text-left text-[11.5px] transition-colors ${
                tab === value
                  ? "font-medium text-[var(--jh-brand)]"
                  : "text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
              }`}
            >
              {tab === value && (
                <motion.span
                  layoutId="jh-settings-tab-active"
                  transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
                  className="pointer-events-none absolute inset-0 rounded-[8px] bg-[var(--jh-brand-soft)] shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
                />
              )}
              {tab === value && (
                <span aria-hidden className="pointer-events-none absolute left-0 top-2 z-10 h-4 w-[2px] rounded-r bg-[var(--jh-brand)]" />
              )}
              <Icon size={14} strokeWidth={1.7} className="relative z-10 shrink-0" />
              <span className="relative z-10 flex-1 truncate">{label}</span>
              {value === "resources" && resourceBadge.state === "error" && (
                <span
                  className="relative z-10 h-2 w-2 shrink-0 rounded-full bg-[var(--jh-rose)]"
                  title={bilingual("资源巡检探针异常", "Resource probe unavailable")}
                />
              )}
              {value === "resources" && resourceBadge.state === "leaks" && (
                <span className="relative z-10 grid h-4 min-w-4 shrink-0 place-items-center rounded-full bg-[var(--jh-amber)] px-1 font-mono text-[9.5px] font-bold tabular-nums text-[color:var(--jh-amber-fg)]">
                  {resourceBadge.count > 99 ? "99+" : resourceBadge.count}
                </span>
              )}
            </button>
          ))}
          <span aria-hidden className="col-span-full my-1.5 hidden h-px bg-[var(--jh-line)] min-[981px]:block" />
          <button
            type="button"
            onClick={() => setTab("tokens")}
            aria-current={tab === "tokens" ? "page" : undefined}
            className={`relative flex min-w-0 items-center gap-2 whitespace-nowrap rounded-[8px] px-2.5 py-2 text-left text-[11.5px] transition-colors ${
              tab === "tokens"
                ? "font-medium text-[var(--jh-brand)]"
                : "text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
            }`}
          >
            {tab === "tokens" && (
              <motion.span
                layoutId="jh-settings-tab-active"
                transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
                className="pointer-events-none absolute inset-0 rounded-[8px] bg-[var(--jh-brand-soft)] shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
              />
            )}
            {tab === "tokens" && (
              <span aria-hidden className="pointer-events-none absolute left-0 top-2 z-10 h-4 w-[2px] rounded-r bg-[var(--jh-brand)]" />
            )}
            <Palette size={14} strokeWidth={1.7} className="relative z-10 shrink-0" />
            <span className="relative z-10 truncate">{bilingual("外观主题", "Appearance")}</span>
          </button>
        </nav>
      </aside>

      <div className="min-h-0 min-w-0 overflow-y-auto [scrollbar-gutter:stable]">
        <div className="mx-auto w-full max-w-[1060px] px-5 py-5 max-[720px]:px-3 max-[720px]:py-4">
          <Suspense fallback={<div className="py-8 text-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
            {tab === "providers" && <ProvidersTab />}
            {tab === "skills" && <SkillsTab />}
            {tab === "proxies" && <ProxiesTab />}
            {tab === "runtimes" && <RuntimesTab />}
            {tab === "resources" && <ResourcesTab />}
            {tab === "notifications" && <NotificationsTab />}
            {tab === "watchdog" && <WatchdogTab />}
            {tab === "audit" && <AuditTab />}
            {tab === "account" && <AccountTab />}
            {tab === "tokens" && <TokensTab />}
          </Suspense>
        </div>
      </div>
    </div>
  );
}

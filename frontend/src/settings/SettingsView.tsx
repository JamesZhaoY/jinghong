import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { Suspense } from "react";
import { Bell, BookOpenCheck, KeyRound, Network, Package, ScrollText, Shield, ShieldCheck } from "lucide-react";
import { lazyRetry } from "@/lib/lazyRetry";
import { useUi } from "@/stores/ui";

const ProvidersTab = lazyRetry(() => import("./ProvidersTab").then((m) => ({ default: m.ProvidersTab })));
const ProxiesTab = lazyRetry(() => import("./ProxiesTab").then((m) => ({ default: m.ProxiesTab })));
const RuntimesTab = lazyRetry(() => import("./RuntimesTab").then((m) => ({ default: m.RuntimesTab })));
const NotificationsTab = lazyRetry(() => import("./NotificationsTab").then((m) => ({ default: m.NotificationsTab })));
const WatchdogTab = lazyRetry(() => import("./WatchdogTab").then((m) => ({ default: m.WatchdogTab })));
const AuditTab = lazyRetry(() => import("./AuditTab").then((m) => ({ default: m.AuditTab })));
const AccountTab = lazyRetry(() => import("./AccountTab").then((m) => ({ default: m.AccountTab })));
const SkillsTab = lazyRetry(() => import("@/knowledge/SkillsTab").then((m) => ({ default: m.SkillsTab })));

type SettingsTab = ReturnType<typeof useUi.getState>["settingsTab"];

const TABS: Array<{ value: SettingsTab; label: string; icon: typeof KeyRound }> = [
  { value: "providers", get label() { return tr("模型配置"); }, icon: KeyRound },
  { value: "skills", get label() { return bilingual("技能库", "Skills"); }, icon: BookOpenCheck },
  { value: "proxies", get label() { return tr("代理配置"); }, icon: Network },
  { value: "runtimes", get label() { return tr("版本与环境"); }, icon: Package },
  { value: "notifications", get label() { return tr("推送通知"); }, icon: Bell },
  { value: "watchdog", get label() { return tr("系统看门狗"); }, icon: Shield },
  { value: "audit", get label() { return tr("审计日志"); }, icon: ScrollText },
  { value: "account", get label() { return tr("账户安全"); }, icon: ShieldCheck },
];

export function SettingsView() {
  const tab = useUi((state) => state.settingsTab);
  const setTab = useUi((state) => state.setSettingsTab);

  return (
    <div className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-[1180px] flex-col gap-3 px-3 py-4 sm:px-5">
        <header>
          <h2 className="text-[17px] font-semibold tracking-tight">{tr("系统设置")}</h2>
          <p className="mt-0.5 text-[11px] text-tx3">{bilingual("管理模型、技能、运行环境、通知和安全。", "Manage models, skills, runtime, notifications and security.")}</p>
        </header>

        <div className="grid min-w-0 grid-cols-1 items-start gap-3.5 lg:grid-cols-[168px_minmax(0,1fr)]">
          <nav aria-label={tr("设置分区")} className="grid grid-cols-2 gap-1 sm:flex sm:flex-wrap lg:grid lg:grid-cols-1 lg:flex-col">
            {TABS.map(({ value, label, icon: Icon }) => (
              <button
                key={value}
                type="button"
                onClick={() => setTab(value)}
                aria-current={tab === value ? "page" : undefined}
                className={`flex min-w-0 items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[11px] transition-colors ${
                  tab === value
                    ? "bg-accent/13 text-tx"
                    : "text-tx3 hover:bg-accent/8 hover:text-tx2"
                }`}
              >
                <Icon size={14} strokeWidth={1.7} className="shrink-0" />
                <span className="truncate">{label}</span>
              </button>
            ))}
          </nav>

          <div className="min-w-0">
            <Suspense fallback={<div className="py-8 text-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
              {tab === "providers" && <ProvidersTab />}
              {tab === "skills" && <SkillsTab />}
              {tab === "proxies" && <ProxiesTab />}
              {tab === "runtimes" && <RuntimesTab />}
              {tab === "notifications" && <NotificationsTab />}
              {tab === "watchdog" && <WatchdogTab />}
              {tab === "audit" && <AuditTab />}
              {tab === "account" && <AccountTab />}
            </Suspense>
          </div>
        </div>
      </div>
    </div>
  );
}

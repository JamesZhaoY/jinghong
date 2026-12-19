import { tr } from "@/i18n";
import { Bell, KeyRound, Network, Package, ScrollText, Shield, ShieldCheck } from "lucide-react";
import { ProvidersTab } from "./ProvidersTab";
import { ProxiesTab } from "./ProxiesTab";
import { RuntimesTab } from "./RuntimesTab";
import { NotificationsTab } from "./NotificationsTab";
import { WatchdogTab } from "./WatchdogTab";
import { AuditTab } from "./AuditTab";
import { AccountTab } from "./AccountTab";
import { useUi } from "@/stores/ui";

type SettingsTab = "providers" | "proxies" | "runtimes" | "notifications" | "watchdog" | "audit" | "account";

const TABS: Array<{ value: SettingsTab; label: string; icon: typeof KeyRound }> = [
  { value: "providers", get label() { return tr("模型配置"); }, icon: KeyRound },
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
          <p className="mt-0.5 text-[11px] text-tx3">{tr("模型、代理、运行时、通知推送、系统看门狗、审计日志与账户安全。")}</p>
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
            {tab === "providers" && <ProvidersTab />}
            {tab === "proxies" && <ProxiesTab />}
            {tab === "runtimes" && <RuntimesTab />}
            {tab === "notifications" && <NotificationsTab />}
            {tab === "watchdog" && <WatchdogTab />}
            {tab === "audit" && <AuditTab />}
            {tab === "account" && <AccountTab />}
          </div>
        </div>
      </div>
    </div>
  );
}

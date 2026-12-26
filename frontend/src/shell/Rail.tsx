import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { LanguageToggle } from "@/components/ui/LanguageToggle";
import { useEffect, useState } from "react";
import { Sun, Moon, LogOut, Ellipsis } from "lucide-react";
import { useUi, type ViewName } from "@/stores/ui";
import { clearAllPersistedDrafts } from "@/stores/drafts";
import { post } from "@/lib/api";
import { useMediaQuery, usePendingProposals, useSystemStatus } from "./useHotkeysBridge";
import { useUpdate } from "@/stores/update";
import { useGlobalHotkeys } from "./useHotkeys";
import { viewNames, views } from "./navigation";

const MOBILE_PRIMARY: ViewName[] = ["home", "chat", "space", "docs"];

export function Rail() {
  const view = useUi((s) => s.view);
  const theme = useUi((s) => s.theme);
  const setView = useUi((s) => s.setView);
  const toggleTheme = useUi((s) => s.toggleTheme);
  const [moreOpen, setMoreOpen] = useState(false);
  const pending = usePendingProposals();
  const status = useSystemStatus();
  const compact = useMediaQuery("(max-width: 980px)");
  const updateAvailable = useUpdate((s) => s.available);
  useGlobalHotkeys();

  useEffect(() => {
    void useUpdate.getState().checkIfStale();
  }, []);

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
          title={updateAvailable ? tr("更多 · 有新版本可更新") : tr("更多")}
          className={`relative grid h-12 min-w-0 flex-1 place-items-center rounded-lg ${moreActive ? "bg-accent/13 text-accent" : "text-tx3"}`}
          onClick={() => setMoreOpen((open) => !open)}
        >
          {moreActive && <span className="absolute inset-x-3 top-0 h-[2px] rounded-b-sm bg-accent" />}
          <span className="flex flex-col items-center gap-0.5"><Ellipsis size={18} strokeWidth={1.7} /><span className="text-[10px] leading-none">{tr("更多")}</span></span>
          {pending > 0 && (
            <span
              aria-label={tr("{0} 条待审核", pending)}
              className="absolute right-1.5 top-1 grid min-w-[15px] h-[15px] place-items-center rounded-full bg-amber px-1 font-mono text-[9px] font-semibold leading-none text-[color:var(--amber-fg)] ring-2 ring-panel"
            >
              {pending > 99 ? "99+" : pending}
            </span>
          )}
          {updateAvailable && pending <= 0 && (
            <span className="absolute right-2 top-2 h-[6px] w-[6px] rounded-full bg-danger ring-2 ring-panel" />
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
            <div className="fixed inset-x-2 bottom-[calc(58px+env(safe-area-inset-bottom)+8px)] z-50 grid max-h-[calc(100dvh-80px-env(safe-area-inset-bottom))] grid-cols-2 gap-1 overflow-y-auto rounded-xl border border-line-strong bg-elev p-2 shadow-[var(--shadow-overlay)]">
              {viewNames.filter((name) => !MOBILE_PRIMARY.includes(name)).map((name) => (
                <NavButton
                  key={name}
                  name={name}
                  active={view === name}
                  onClick={() => {
                    setView(name);
                    setMoreOpen(false);
                  }}
                  badge={name === "review" ? pending : 0}
                  dot={name === "settings" && updateAvailable}
                  wide
                />
              ))}
              <button type="button" className="flex h-11 items-center gap-2 rounded-lg px-3 text-left text-[12px] text-tx3 hover:bg-accent/8 hover:text-tx" onClick={() => { toggleTheme(); setMoreOpen(false); }}>
                {theme === "dark" ? <Sun size={16} strokeWidth={1.7} /> : <Moon size={16} strokeWidth={1.7} />}
                {tr("切换主题")}
              </button>
              <LanguageToggle variant="menu" onSelect={() => setMoreOpen(false)} />
              <button type="button" className="col-span-2 flex h-11 items-center justify-center gap-2 rounded-lg border-t border-line px-3 text-[12px] text-tx3 hover:bg-danger/8 hover:text-danger" onClick={() => { void logout(); setMoreOpen(false); }}>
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
    <nav aria-label={tr("主导航")} className="flex min-h-0 flex-col items-center gap-0.5 overflow-y-auto border-r border-line bg-panel py-2.5 [&>*:not(.flex-1)]:shrink-0">
      <div
        className="mb-3 grid h-[36px] w-[36px] place-items-center overflow-hidden rounded-[9px] border border-accent/30"
        style={{ background: "linear-gradient(160deg,rgba(126,139,240,.22),rgba(126,139,240,.05))" }}
        title={tr("翩若惊鸿")}
      >
        {/* 品牌图标沿用 public/logo.svg（振翅天鹅），不要改成通用盾牌。 */}
        <img src={`${import.meta.env.BASE_URL}logo.svg`} alt={tr("翩若惊鸿")} width={36} height={36} className="rounded-[9px]" />
      </div>

      {viewNames.map((name) => (
        <NavButton
          key={name}
          name={name}
          active={view === name}
          onClick={() => setView(name)}
          badge={name === "review" ? pending : 0}
          dot={name === "settings" && updateAvailable}
        />
      ))}

      <div className="flex-1" />

      <div
        className="flex flex-col gap-1.5 pb-1.5"
        aria-label={tr("运行环境：自上而下为工作台、代理网关、Camoucat 浏览器")}
      >
        <Dot ok={status.appOk} label={status.appOk ? tr("工作台在线") : tr("工作台离线")} />
        <Dot ok={status.gatewayOk} label={status.gatewayOk ? tr("代理网关在线") : tr("代理网关离线")} />
        <Dot ok={status.browserOk} label={status.browserOk ? tr("浏览器就绪") : tr("浏览器未安装")} />
      </div>

      <LanguageToggle variant="rail" />
      <button
        type="button"
        aria-label={tr("切换主题 ⌘J")}
        title={tr("切换主题 ⌘J")}
        onClick={toggleTheme}
        className="grid h-8 w-[38px] place-items-center rounded-lg text-tx3 transition-colors hover:bg-accent/10 hover:text-tx2"
      >
        {theme === "dark" ? <Sun size={16} strokeWidth={1.7} /> : <Moon size={16} strokeWidth={1.7} />}
      </button>
      <button
        type="button"
        aria-label={tr("退出登录")}
        title={tr("退出登录")}
        onClick={logout}
        className="grid h-8 w-[38px] place-items-center rounded-lg text-tx3 transition-colors hover:bg-danger/10 hover:text-danger"
      >
        <LogOut size={16} strokeWidth={1.7} />
      </button>
    </nav>
  );
}

function NavButton({
  name,
  active,
  onClick,
  badge,
  dot,
  wide = false,
  bottom = false,
}: {
  name: ViewName;
  active: boolean;
  onClick: () => void;
  badge: number;
  dot?: boolean;
  wide?: boolean;
  bottom?: boolean;
}) {
  const Icon = views[name].icon;
  const label = views[name].label();
  return (
    <button
      type="button"
      aria-label={label}
      aria-current={active ? "page" : undefined}
      title={label}
      onClick={onClick}
      className={`relative ${bottom ? "flex h-12 min-w-0 flex-1 flex-col items-center justify-center gap-0.5 text-[10px]" : wide ? "flex h-11 w-full items-center justify-start gap-2 px-3 text-[12px]" : "grid h-[34px] w-[38px] place-items-center"} rounded-lg transition-colors ${
        active ? "bg-accent/13 text-accent" : "text-tx3 hover:bg-accent/8 hover:text-tx2"
      }`}
    >
      {active && <span className={`absolute rounded-sm bg-accent ${bottom ? "inset-x-3 top-0 h-[2px]" : wide ? "left-0 h-[15px] w-[2px]" : "-left-[9px] h-[15px] w-[2px]"}`} />}
      <Icon size={18} strokeWidth={1.7} />
      {(wide || bottom) && <span className={wide ? "flex-1 text-left" : "max-w-full truncate leading-none"}>{bottom && name === "docs" ? bilingual("文档", "Docs") : label}</span>}
      {dot && (
        <span className="absolute right-1 top-1 h-[6px] w-[6px] rounded-full bg-danger ring-2 ring-panel" aria-label={tr("有新版本")} />
      )}
      {badge > 0 && (
        <span className="absolute right-1 top-0.5 grid h-[14px] min-w-[14px] place-items-center rounded-full bg-amber px-1 text-[9px] font-bold text-[color:var(--amber-fg)]">
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </button>
  );
}

function Dot({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className={`mx-auto h-[5px] w-[5px] rounded-full ${ok ? "bg-teal" : "bg-tx3/50"}`}
    />
  );
}

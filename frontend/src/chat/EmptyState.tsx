import { tr } from "@/i18n";
import { bilingual as t } from "@/i18n/locale";

import { useEffect, type MouseEvent } from "react";
import { ArrowUpRight, KeyRound } from "lucide-react";
import { useChatProviders } from "@/stores/chatProviders";
import { filterChatProviders } from "@/stores/providersApi";
import { useUi } from "@/stores/ui";
import { cn } from "@/components/ui/cn";

export function EmptyState({ fill }: { fill: (value: string) => void }) {
  const setView = useUi((s) => s.setView);
  const setSettingsTab = useUi((s) => s.setSettingsTab);
  const providersCount = useChatProviders((s) => filterChatProviders(s.providers).length);
  const providersLoadedAt = useChatProviders((s) => s.loadedAt);

  useEffect(() => {
    void useChatProviders.getState().load();
  }, []);

  const noProviders = providersLoadedAt > 0 && providersCount === 0;
  const cards = [
    {
      tag: "PROTO",
      accent: "brand" as const,
      title: t("签名与认证逆向", "Signature and auth reverse engineering"),
      desc: t("协议抓取 JS/WASM，REA 离线还原签名。", "Capture JS/WASM and recover the signature offline with REA."),
      prompt: t(
        "请对该站点的签名与认证流程做协议级分析：抓取 JS/WASM，还原签名算法并给出可复现步骤。",
        "Analyze this site's signing and auth flow at the protocol layer: capture JS/WASM, recover the signature algorithm and document reproducible steps."
      ),
    },
    {
      tag: "FOX",
      accent: "emerald" as const,
      title: t("Turnstile 隐身绕过", "Turnstile stealth bypass"),
      desc: t("对齐 GeoIP 指纹，降级 Camoufox 接管。", "Align GeoIP fingerprints and fall back to Camoufox takeover."),
      prompt: t(
        "请分析该站点的 Turnstile 人机验证：优先协议层绕过，必要时降级到 Camoufox 浏览器接管。",
        "Analyze this site's Turnstile challenge: prefer a protocol-level bypass, and fall back to Camoufox takeover when needed."
      ),
    },
    {
      tag: "BATCH",
      accent: "amber" as const,
      title: t("代理轮换与邮箱验证", "Proxy rotation and email verification"),
      desc: t("轮换代理与邮箱，提取 OTP 入库。", "Rotate proxies and mailboxes, then capture OTPs into the vault."),
      prompt: t(
        "请批量注册该站点账号：轮换代理与邮箱，自动提取邮箱验证码，并把可用结果整理入库。",
        "Batch-register accounts on this site: rotate proxies and mailboxes, capture email codes automatically, and archive usable results."
      ),
    },
  ];
  const accentBadge = (accent: "brand" | "emerald" | "amber") =>
    accent === "emerald"
      ? "text-[var(--jh-emerald)] bg-[var(--jh-emerald-soft)]"
      : accent === "amber"
        ? "text-[var(--jh-amber)] bg-[var(--jh-amber-soft)]"
        : "text-[var(--jh-brand)] bg-[var(--jh-brand-soft)]";
  const onMove = (e: MouseEvent<HTMLButtonElement>) => {
    const el = e.currentTarget;
    const rect = el.getBoundingClientRect();
    el.style.setProperty("--mx", `${e.clientX - rect.left}px`);
    el.style.setProperty("--my", `${e.clientY - rect.top}px`);
  };

  return (
    <div className="@container relative flex min-h-0 flex-1 flex-col items-center justify-center-safe overflow-auto px-6 py-8 max-sm:px-4 max-sm:py-5">
      <div className="jh-dot-grid pointer-events-none absolute inset-0 opacity-35 [mask-image:radial-gradient(ellipse_62%_56%_at_50%_42%,#000_25%,transparent_100%)]" />
      <div
        className="pointer-events-none absolute inset-x-0 top-0 h-72"
        style={{ background: "radial-gradient(ellipse 48% 68% at 50% 0%, var(--jh-brand-glow), transparent 100%)" }}
      />
      <div className="relative z-10 flex w-full max-w-[820px] flex-none flex-col items-center">
        <div className="flex h-12 w-12 items-center justify-center rounded-[14px] border border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] p-1.5 shadow-[var(--jh-shadow-card)] max-sm:h-10 max-sm:w-10 max-sm:rounded-[12px]">
          <img src={import.meta.env.BASE_URL + "logo.svg"} alt="" width={36} height={36} className="rounded-[10px]" />
        </div>
        <h1 className="mt-4 text-[22px] font-semibold tracking-tight text-[var(--jh-tx-1)] max-sm:mt-3 max-sm:text-[18px]">{t("翩若惊鸿，落地无声", "Silent as a swan's landing")}</h1>
        <p className="mt-1.5 flex flex-wrap items-center justify-center gap-1 text-center text-[12.5px] text-[var(--jh-tx-2)] max-sm:text-[11.5px]">
          <span>{t("协议优先逆向 ·", "Protocol-first reverse engineering ·")}</span>
          <code className="rounded-[5px] border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--jh-tx-1)]">/sandbox</code>
          <span>{t("隔离执行", "isolated execution")}</span>
        </p>
        {noProviders && (
          <div className="mt-4 flex w-full max-w-[620px] flex-wrap items-center justify-between gap-2 rounded-[10px] border border-[var(--jh-amber-line)] bg-[var(--jh-amber-soft)] px-3 py-2.5 text-left">
            <div className="min-w-0 flex-1">
              <div className="text-[11.5px] font-medium text-[var(--jh-tx-1)]">{tr("尚未配置模型供应商")}</div>
              <p className="mt-0.5 text-[10.5px] text-[var(--jh-tx-3)]">{tr("先添加一个 OpenAI / Anthropic / Gemini 兼容模型供应商，即可开始执行任务。")}</p>
            </div>
            <button
              type="button"
              onClick={() => {
                setSettingsTab("providers");
                setView("settings");
              }}
              className="inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-[7px] bg-[var(--jh-brand)] px-2.5 text-[11px] font-medium text-[color:var(--jh-brand-fg)] hover:brightness-105"
            >
              <KeyRound size={12} />
              {tr("前往配置模型")}
            </button>
          </div>
        )}
        <div className="mt-7 grid w-full grid-cols-1 gap-3 max-sm:mt-4 max-sm:gap-2 @[600px]:grid-cols-3">
          {cards.map((card) => (
            <button
              key={card.title}
              type="button"
              onMouseMove={onMove}
              onClick={() => fill(card.prompt)}
              className="jh-surface group relative flex flex-col justify-between overflow-hidden rounded-[12px] p-4 text-left transition-all duration-200 hover:-translate-y-px hover:border-[var(--jh-line-strong)] max-sm:p-3"
            >
              <span
                className="pointer-events-none absolute -inset-px rounded-[12px] opacity-0 transition-opacity duration-200 group-hover:opacity-100"
                style={{
                  background:
                    "radial-gradient(240px circle at var(--mx, 50%) var(--my, 50%), var(--jh-brand-glow), transparent 70%)",
                }}
              />
              <span className="relative z-10">
                <span className="flex items-center justify-between gap-2">
                  <span className={cn("rounded px-1.5 py-0.5 font-mono text-[10px] font-medium", accentBadge(card.accent))}>
                    {card.tag}
                  </span>
                  <ArrowUpRight className="h-3.5 w-3.5 text-[var(--jh-tx-3)] transition-transform duration-150 group-hover:-translate-y-0.5 group-hover:translate-x-0.5 group-hover:text-[var(--jh-tx-1)]" />
                </span>
                <span className="mt-2.5 block text-[13.5px] font-semibold tracking-tight text-[var(--jh-tx-1)]">
                  {card.title}
                </span>
                <span className="mt-1 line-clamp-2 block min-h-[2.75em] text-[12px] leading-snug text-[var(--jh-tx-2)]">
                  {card.desc}
                </span>
              </span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

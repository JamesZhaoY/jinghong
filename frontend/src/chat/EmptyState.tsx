import { tr } from "@/i18n";
import { useEffect, useState } from "react";
import { KeyRound } from "lucide-react";
import { get, listOf } from "@/lib/api";
import { useUi } from "@/stores/ui";

const CARDS = [
  {
    k: "research",
    get title() { return tr("逆向站点登录链路"); },
    get desc() { return tr("抓包、还原签名，产出可归档文档"); },
    get fill() { return tr("逆向这个站点的登录链路，抓包还原签名参数，产出 Markdown 成果并提交归档提案。"); },
  },
  {
    k: "automation",
    get title() { return tr("批量注册并提交凭据"); },
    get desc() { return tr("代理轮换、邮箱验证、凭据提案"); },
    get fill() { return tr("批量注册这批站点，遇到验证码调用视觉辅助，成功后提交凭据提案写入保险库。"); },
  },
  {
    k: "ops",
    get title() { return tr("代理池测活与清理"); },
    get desc() { return tr("并发测活，失败率超阈值自动熔断"); },
    get fill() { return tr("对代理池全量并发测活，熔断异常出口并清理失效条目。"); },
  },
];

export function EmptyState({ fill }: { fill: (value: string) => void }) {
  const setView = useUi((s) => s.setView);
  const setSettingsTab = useUi((s) => s.setSettingsTab);
  const [noProviders, setNoProviders] = useState(false);

  useEffect(() => {
    let alive = true;
    get<unknown>("/api/providers")
      .then((d) => {
        if (!alive) return;
        const list = listOf(d, ["providers", "items"]);
        setNoProviders(list.length === 0);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  return (
    <div className="relative flex min-h-0 flex-1 flex-col items-center justify-center-safe overflow-auto px-5 py-8">
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(rgba(126,139,240,.16)_1px,transparent_1px)] bg-[size:22px_22px] [mask-image:radial-gradient(ellipse_58%_52%_at_50%_40%,#000_28%,transparent_74%)]"
      />
      <div className="relative flex w-full flex-none flex-col items-center">
        <div className="mb-3 grid h-[46px] w-[46px] place-items-center overflow-hidden rounded-xl border border-accent/28 bg-[linear-gradient(160deg,rgba(126,139,240,.2),rgba(126,139,240,.04))]">
          <img src={`${import.meta.env.BASE_URL}logo.svg`} alt={tr("翩若惊鸿")} width={46} height={46} />
        </div>
        <h1 className="text-[18px] font-semibold tracking-[-.01em]">{tr("翩若惊鸿，落地无声")}</h1>
        <p className="mt-1.5 max-w-[420px] text-center text-[11.5px] leading-relaxed text-tx3">
          {tr("受控浏览器、代理池、三引擎邮箱与视觉辅助已就绪。描述目标，jinghong 会拆解为可审计的执行步骤。")}
        </p>
        {noProviders && (
          <div className="mt-4 flex w-full max-w-[620px] flex-wrap items-center justify-between gap-2 rounded-[10px] border border-amber/35 bg-amber/10 px-3 py-2.5 text-left">
            <div className="min-w-0 flex-1">
              <div className="text-[11.5px] font-medium text-tx">{tr("尚未配置模型供应商")}</div>
              <p className="mt-0.5 text-[10.5px] text-tx3">{tr("先添加一个 OpenAI / Anthropic / Gemini 兼容模型供应商，即可开始执行任务。")}</p>
            </div>
            <button
              type="button"
              onClick={() => {
                setSettingsTab("providers");
                setView("settings");
              }}
              className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md bg-accent px-2.5 text-[11px] font-medium text-[color:var(--accent-fg)] hover:brightness-105"
            >
              <KeyRound size={12} />
              {tr("前往配置模型")}
            </button>
          </div>
        )}
        <div className="mt-5 grid w-full max-w-[620px] gap-2 sm:grid-cols-3">
          {CARDS.map((c) => (
            <button
              key={c.k}
              type="button"
              onClick={() => fill(c.fill)}
              onMouseMove={(e) => {
                const r = e.currentTarget.getBoundingClientRect();
                e.currentTarget.style.setProperty("--mx", `${e.clientX - r.left}px`);
                e.currentTarget.style.setProperty("--my", `${e.clientY - r.top}px`);
              }}
              className="group relative overflow-hidden rounded-[10px] border border-line bg-panel p-2.5 text-left transition-[border-color,transform] duration-150 hover:-translate-y-px hover:border-accent/35 focus-visible:border-accent/35"
            >
              <span
                aria-hidden
                className="pointer-events-none absolute inset-0 opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-visible:opacity-100"
                style={{
                  background:
                    "radial-gradient(200px circle at var(--mx,50%) var(--my,0%), rgba(126,139,240,.12), transparent 62%)",
                }}
              />
              <span className="relative block font-mono text-[9.5px] text-tx3">{c.k}</span>
              <b className="relative mt-1 block text-[11.5px] font-medium">{c.title}</b>
              <span className="relative block text-[10px] leading-snug text-tx3">{c.desc}</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

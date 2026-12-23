import { tr } from "@/i18n";
import { bilingual as t } from "@/i18n/locale";

import { useEffect, useState } from "react";
import { KeyRound } from "lucide-react";
import { get, listOf } from "@/lib/api";
import { useUi } from "@/stores/ui";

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
      <div className="relative flex w-full flex-none flex-col items-center">
        <img src={import.meta.env.BASE_URL + "logo.svg"} alt="" width={42} height={42} className="mb-4 rounded-lg" />
        <h1 className="text-lg font-medium tracking-tight">{t("今天想完成什么？", "What would you like to do?")}</h1>
        <p className="mt-1.5 text-center text-xs text-tx3">{t("说出目标，或输入站点查找已归档的资料。", "Describe your goal or enter a site to find saved work.")}</p>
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
        <div className="mt-5 flex flex-wrap justify-center gap-1.5 text-[11px] text-tx2">
          {[
            [t("检查页面", "Check a page"), t("请为这个测试页面整理功能检查步骤：", "Plan functional checks for this test page: ")],
            [t("整理资料", "Organize notes"), t("请根据我引用的资料整理一份 Markdown 文档，标明依据和待核实项。", "Summarize my references as Markdown with evidence and open questions.")],
            [t("复核结果", "Review results"), t("请对照原始目标与现有证据，整理可复现的步骤并列出未验证项。", "Compare the goal and evidence. List reproducible steps and unverified items.")],
          ].map(([title, prompt]) => <button key={title} type="button" onClick={() => fill(prompt)}
            className="rounded-md border border-line px-3 py-1.5 hover:border-accent/35 hover:text-accent">{title}</button>)}
        </div>
      </div>
    </div>
  );
}

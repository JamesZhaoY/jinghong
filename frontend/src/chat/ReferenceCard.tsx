import { tr } from "@/i18n";
import { useState } from "react";
import { FileText, KeyRound, ShieldQuestion } from "lucide-react";
import { useEvents } from "@/stores/events";
import type { ReferenceRef } from "@/lib/types";

export function ReferenceCard({
  runId,
  reference,
  disabled,
}: {
  runId: string;
  reference: ReferenceRef;
  disabled?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  if (!reference) return null;
  const vault = reference.kind === "vault";
  const Icon = vault ? KeyRound : FileText;

  const answer = async (decision: "approve" | "deny", scope: "once" | "session") => {
    setBusy(true);
    await useEvents.getState().resolveReference(runId, decision, scope, reference.requestId);
    setBusy(false);
  };

  return (
    <div className="my-3 overflow-hidden rounded-[10px] border border-amber/32 bg-[linear-gradient(180deg,rgba(227,165,74,.08),rgba(227,165,74,.02))]">
      <div className="flex items-center gap-2 border-b border-amber/16 px-3 py-2 text-[11.5px] font-medium text-amber">
        <ShieldQuestion size={14} strokeWidth={1.7} />
        {tr("引用授权")}
      </div>
      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        <div className="flex items-start gap-2">
          <Icon size={14} strokeWidth={1.7} className="mt-0.5 flex-none text-amber" />
          <div className="min-w-0 text-[11.5px] leading-relaxed text-tx2">
            <p>
              jinghong {tr(
                reference.tool === "vault_totp_code"
                  ? "申请获取 2FA 动态码"
                  : vault
                    ? "申请读取保险库密钥"
                    : "申请引用归档文档"
              )}：
              <b className="font-medium text-tx"> {reference.label || reference.target}</b>
            </p>
            <p className="mt-0.5 font-mono text-[10px] text-tx3">{reference.target}</p>
          </div>
        </div>
        {vault && (
          <p className="text-[10.5px] leading-relaxed text-amber/90">
            {tr(
              reference.tool === "vault_totp_code"
                ? "仅生成当前一次性动态验证码供本次验证使用，原始 2FA 种子密钥绝不暴露给模型或写入对话记录。"
                : "密钥值不会进入对话记录；授权后 jinghong 只在需要它的请求里使用占位句柄。"
            )}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-2">
          <button
            type="button"
            disabled={disabled || busy}
            onClick={() => void answer("deny", "once")}
            className="h-7 rounded-[7px] border border-line-strong px-2.5 text-[11px] text-tx2 hover:bg-accent/8 disabled:opacity-50"
          >
            {tr("拒绝")}
          </button>
          <button
            type="button"
            disabled={disabled || busy}
            onClick={() => void answer("approve", "once")}
            className="h-7 rounded-[7px] border border-amber/40 px-2.5 text-[11px] font-medium text-amber hover:bg-amber/10 disabled:opacity-50"
          >
            {tr("仅本次")}
          </button>
          <button
            type="button"
            disabled={disabled || busy}
            onClick={() => void answer("approve", "session")}
            className="h-7 rounded-[7px] bg-amber px-2.5 text-[11px] font-semibold text-[#1c1305] hover:brightness-105 disabled:opacity-50"
          >
            {tr(vault ? "本会话允许此条目" : "本会话允许")}
          </button>
        </div>
      </div>
    </div>
  );
}

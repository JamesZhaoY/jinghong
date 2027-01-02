import { tr } from "@/i18n";
import { useState } from "react";
import { Code2, CreditCard, FileText, KeyRound, ShieldAlert, ShieldQuestion } from "lucide-react";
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
  const isSource = reference.kind === "source" || reference.tool === "source_reference";
  const isWatchdog = reference.kind === "watchdog" || reference.tool?.startsWith("watchdog:");
  const isCardCvv = reference.tool === "vault_card_cvv";
  const isHighRisk = isCardCvv || isWatchdog;
  const isBankCard = isCardCvv || reference.detail?.entry_kind === "bank_card";
  const Icon = isWatchdog ? ShieldAlert : isBankCard ? CreditCard : vault ? KeyRound : isSource ? Code2 : FileText;

  const answer = async (decision: "approve" | "deny", scope: "once" | "session") => {
    setBusy(true);
    await useEvents.getState().resolveReference(runId, decision, isHighRisk ? "once" : scope, reference.requestId);
    setBusy(false);
  };

  return (
    <div
      data-reference-card={reference.tool || "reference"}
      className={
        isHighRisk
          ? "my-3 overflow-hidden rounded-[10px] border border-[var(--jh-rose-line)] bg-[linear-gradient(180deg,var(--jh-rose-soft),transparent)]"
          : "my-3 overflow-hidden rounded-[10px] border border-[var(--jh-amber-line)] bg-[linear-gradient(180deg,var(--jh-amber-soft),transparent)]"
      }
    >
      <div
        className={
          isHighRisk
            ? "flex items-center gap-2 border-b border-danger/20 px-3 py-2 text-[11.5px] font-medium text-danger"
            : "flex items-center gap-2 border-b border-amber/16 px-3 py-2 text-[11.5px] font-medium text-amber"
        }
      >
        {isHighRisk ? <ShieldAlert size={14} strokeWidth={1.7} /> : <ShieldQuestion size={14} strokeWidth={1.7} />}
        {isWatchdog
          ? tr("系统看门狗 · 高风险动作确认")
          : isCardCvv
            ? tr("高敏感审批 · 银行卡 CVV")
            : tr("引用授权")}
      </div>
      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        <div className="flex items-start gap-2">
          <Icon
            size={14}
            strokeWidth={1.7}
            className={`mt-0.5 flex-none ${isHighRisk ? "text-danger" : "text-amber"}`}
          />
          <div className="min-w-0 text-[11.5px] leading-relaxed text-tx2">
            <p>
              jinghong{" "}
              {tr(
                isWatchdog
                  ? "申请执行高风险动作"
                  : isCardCvv
                    ? "申请获取银行卡 CVV 安全码"
                    : reference.tool === "vault_totp_code"
                      ? "申请获取 2FA 动态码"
                      : isBankCard
                        ? "申请读取银行卡号与有效期"
                        : vault
                          ? "申请读取保险库密钥"
                          : isSource
                            ? "申请读取源码库脚本"
                            : "申请引用归档文档"
              )}
              ：
              <b className="font-medium text-tx"> {reference.label || reference.target}</b>
            </p>
            {isWatchdog && (reference.detail?.risk_note || reference.detail?.rule_id) && (
              <p className="mt-1 text-[10.5px] text-danger/90">
                {reference.detail?.risk_note || ""}
                {reference.detail?.rule_id ? ` (${reference.detail.rule_id})` : ""}
              </p>
            )}
            {isBankCard && (reference.detail?.card_masked || reference.detail?.card_expiry) && (
              <div className="mt-1.5 inline-flex flex-wrap items-center gap-2 rounded-md border border-line bg-bg/70 px-2 py-1 font-mono text-[10.5px]">
                {reference.detail?.card_brand && (
                  <span className="rounded bg-elev px-1 py-px text-[9.5px] text-tx2">
                    {reference.detail.card_brand}
                  </span>
                )}
                {reference.detail?.card_masked && (
                  <span className="text-tx" data-ref-card-masked>
                    {reference.detail.card_masked}
                  </span>
                )}
                {reference.detail?.card_expiry && (
                  <span className="text-tx2" data-ref-card-expiry>
                    {tr("有效期")} {reference.detail.card_expiry}
                  </span>
                )}
                <span className="text-tx3" data-ref-card-cvv>
                  CVV •••
                </span>
              </div>
            )}
            {isSource && (reference.detail?.filename || reference.detail?.language || reference.detail?.site) && (
              <div className="mt-1.5 inline-flex flex-wrap items-center gap-1.5 rounded-md border border-line bg-bg/70 px-2 py-1 font-mono text-[10px] text-tx2">
                {reference.detail?.filename && <span className="text-tx">{reference.detail.filename}</span>}
                {reference.detail?.language && (
                  <span className="rounded bg-elev px-1 py-px text-[9.5px] text-tx2">{reference.detail.language}</span>
                )}
                {reference.detail?.site && <span className="text-tx3">{reference.detail.site}</span>}
              </div>
            )}
            <p className="mt-0.5 break-all font-mono text-[10px] text-tx3">
              {isWatchdog && reference.detail?.target ? reference.detail.target : reference.target}
            </p>
          </div>
        </div>
        {isWatchdog && (
          <p className="text-[10.5px] leading-relaxed text-danger/90">
            {tr("本次确认仅针对当前动作与目标生效，不会关闭或降级本会话的系统看门狗保护。")}
          </p>
        )}
        {vault && (
          <p className={`text-[10.5px] leading-relaxed ${isCardCvv ? "text-danger/90" : "text-amber/90"}`}>
            {tr(
              isCardCvv
                ? "CVV 安全码每次获取均须独立人工审批，不支持本会话免审。批准后仅签发一次性占位句柄供受控提交接口（browser_type / protocol_http_request）填入，绝不以明文进入对话记录或脚本。"
                : reference.tool === "vault_totp_code"
                  ? "仅生成当前一次性动态验证码供本次验证使用，原始 2FA 种子密钥绝不暴露给模型或写入对话记录。"
                  : isBankCard
                    ? "本次仅授权脱敏卡号句柄与明文有效日期，不包含 CVV 安全码；如需使用 CVV 将单独发起高敏感审批。"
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
            className={
              isHighRisk
                ? "h-7 rounded-[7px] bg-danger px-2.5 text-[11px] font-semibold text-[color:var(--jh-rose-fg)] hover:brightness-105 disabled:opacity-50"
                : "h-7 rounded-[7px] border border-amber/40 px-2.5 text-[11px] font-medium text-amber hover:bg-amber/10 disabled:opacity-50"
            }
          >
            {isWatchdog ? tr("仅本次确认执行") : isCardCvv ? tr("仅本次批准获取 CVV") : tr("仅本次")}
          </button>
          {!isHighRisk && (
            <button
              type="button"
              disabled={disabled || busy}
              onClick={() => void answer("approve", "session")}
              className="h-7 rounded-[7px] bg-amber px-2.5 text-[11px] font-semibold text-[color:var(--amber-fg)] hover:brightness-105 disabled:opacity-50"
            >
              {tr(vault ? "本会话允许此条目" : "本会话允许")}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

import { tr } from "@/i18n";
import { Check, Copy, Eye, EyeOff } from "lucide-react";
import type { BankCardInfo, BankCardSecret } from "@/lib/types";
import { IconButton } from "@/components/ui/primitives";
import { RevealCountdown } from "@/components/SecretReveal";

export type BankCardCopyField = "card_number" | "cvv" | "expiry";

export interface BankCardCellProps {
  cardInfo?: BankCardInfo;
  revealed?: BankCardSecret;
  secondsLeft?: number;
  expiresAt?: number;
  label: string;
  onReveal: () => void;
  onHide: () => void;
  onCopyField: (field: BankCardCopyField) => void;
  copiedField?: "" | BankCardCopyField;
  copyingField?: "" | BankCardCopyField;
}

export function BankCardCell({
  cardInfo,
  revealed,
  secondsLeft,
  expiresAt,
  label,
  onReveal,
  onHide,
  onCopyField,
  copiedField = "",
  copyingField = "",
}: BankCardCellProps) {
  const visible = Boolean(revealed);
  const displayNumber = visible
    ? revealed?.card_number_formatted || revealed?.card_number || "•••• ••••"
    : cardInfo?.masked_number || "•••• •••• •••• ••••";
  const displayExpiry = revealed?.expiry || cardInfo?.expiry || "—";
  const hasCvv = visible ? Boolean(revealed?.cvv) : cardInfo?.has_cvv !== false;
  const displayCvv = visible ? (revealed?.cvv || "—") : hasCvv ? "•••" : "—";

  return (
    <div className="flex min-w-0 flex-col gap-0.5 py-0.5" data-bank-card-cell>
      <div className="flex min-w-0 items-center gap-0.5">
        <code
          data-card-number
          className={`min-w-0 truncate font-mono text-[11px] tracking-[.04em] tabular-nums ${
            visible ? "font-medium text-amber" : "text-tx"
          }`}
          title={visible ? tr("正在显示完整卡号") : tr("卡号已脱敏")}
        >
          {displayNumber}
        </code>
        <IconButton
          label={copiedField === "card_number" ? tr("已复制") : tr("复制{0}卡号（不显示明文）", label)}
          onClick={() => onCopyField("card_number")}
          disabled={copyingField === "card_number"}
          className={`shrink-0 ${copiedField === "card_number" ? "text-teal" : ""}`}
        >
          {copiedField === "card_number" ? <Check size={12} strokeWidth={1.9} /> : <Copy size={12} strokeWidth={1.7} />}
        </IconButton>
        <IconButton
          label={visible ? tr("立即隐藏{0}卡号与 CVV", label) : tr("显示{0}完整卡号与 CVV", label)}
          onClick={visible ? onHide : onReveal}
          className={`shrink-0 ${visible ? "text-amber" : ""}`}
        >
          {visible ? <EyeOff size={13} strokeWidth={1.7} /> : <Eye size={13} strokeWidth={1.7} />}
        </IconButton>
        {visible && (expiresAt ? (
          <RevealCountdown expiresAt={expiresAt} className="shrink-0 font-mono text-[9.5px] text-amber tabular-nums" />
        ) : typeof secondsLeft === "number" ? (
          <span className="shrink-0 font-mono text-[9.5px] text-amber tabular-nums">{secondsLeft}s</span>
        ) : null)}
      </div>
      <div className="flex min-w-0 items-center gap-1.5 text-[10px]">
        <button
          type="button"
          onClick={() => onCopyField("expiry")}
          disabled={!displayExpiry || displayExpiry === "—"}
          className="inline-flex items-center gap-1 rounded px-1 py-px font-mono text-tx2 transition-colors hover:bg-accent/10 hover:text-tx disabled:pointer-events-none"
          title={tr("点击复制有效日期")}
          data-card-expiry
        >
          <span className="text-[9.5px] text-tx3">{tr("有效期")}</span>
          <span className={copiedField === "expiry" ? "text-teal tabular-nums" : "tabular-nums"}>
            {displayExpiry}
          </span>
        </button>
        <span className="text-tx3/60">·</span>
        <span className="inline-flex items-center gap-0.5 font-mono" data-card-cvv>
          <span className="text-[9.5px] text-tx3">CVV</span>
          <code
            className={`px-0.5 text-[10px] tracking-[.08em] tabular-nums ${
              visible ? "font-semibold text-amber" : "text-tx3"
            }`}
            title={visible ? tr("正在显示 CVV 明文") : tr("CVV 已隐藏")}
          >
            {displayCvv}
          </code>
          {hasCvv && (
            <IconButton
              label={copiedField === "cvv" ? tr("已复制") : tr("复制{0} CVV（不显示明文）", label)}
              onClick={() => onCopyField("cvv")}
              disabled={copyingField === "cvv"}
              className={`h-5 w-5 shrink-0 ${copiedField === "cvv" ? "text-teal" : ""}`}
            >
              {copiedField === "cvv" ? <Check size={11} strokeWidth={1.9} /> : <Copy size={11} strokeWidth={1.7} />}
            </IconButton>
          )}
        </span>
      </div>
    </div>
  );
}

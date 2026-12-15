import { tr } from "@/i18n";
import { useRef, useState } from "react";
import { AlertTriangle, Check, MonitorPlay } from "lucide-react";
import { useUi } from "@/stores/ui";

function normalize(code: string) {
  return code.replace(/[^0-9a-zA-Z]/g, "").slice(0, 6);
}

export function HitlCard({
  runId,
  browserId,
  reason,
  onResume,
  disabled,
}: {
  runId: string;
  browserId?: string;
  reason: string;
  onResume: (note: string) => void;
  disabled?: boolean;
}) {
  const [digits, setDigits] = useState<string[]>(Array(6).fill(""));
  const refs = useRef<Array<HTMLInputElement | null>>([]);

  const setAt = (i: number, v: string) => {
    setDigits((cur) => {
      const next = [...cur];
      next[i] = v.slice(-1);
      return next;
    });
  };

  const onPaste = (e: React.ClipboardEvent<HTMLDivElement>) => {
    const text = normalize(e.clipboardData.getData("text"));
    if (!text) return;
    e.preventDefault();
    const next = Array(6).fill("");
    text.split("").forEach((ch, i) => {
      next[i] = ch;
    });
    setDigits(next);
    refs.current[Math.min(text.length, 5)]?.focus();
  };

  const code = digits.join("");
  const showCode = /验证码|动态码|otp|captcha/i.test(reason);
  const openStage = useUi((s) => s.openStage);

  return (
    <div className="my-3 overflow-hidden rounded-[10px] border border-amber/32 bg-[linear-gradient(180deg,rgba(227,165,74,.09),rgba(227,165,74,.02))]">
      <div className="flex items-center gap-2 border-b border-amber/16 px-3 py-2 text-[11.5px] font-medium text-amber">
        <AlertTriangle size={14} strokeWidth={1.7} />
        {tr("等待人工确认")}
      </div>
      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        <p className="text-[11.5px] leading-relaxed text-tx2 [overflow-wrap:anywhere]">{reason}</p>
        {showCode && <div className="flex gap-1.5" onPaste={onPaste}>
          {digits.map((d, i) => (
            <input
              key={i}
              ref={(el) => {
                refs.current[i] = el;
              }}
              value={d}
              inputMode="numeric"
              aria-label={tr("动态码第 {0} 位", i + 1)}
              maxLength={1}
              onChange={(e) => {
                setAt(i, e.target.value);
                if (e.target.value && i < 5) refs.current[i + 1]?.focus();
              }}
              onKeyDown={(e) => {
                if (e.key === "Backspace" && !digits[i] && i > 0) refs.current[i - 1]?.focus();
              }}
              className="grid h-[34px] w-7 place-items-center rounded-md border border-line-strong bg-bg text-center font-mono text-[13px] text-tx outline-none focus:border-accent/55"
            />
          ))}
        </div>}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => openStage(browserId || "", runId)}
            className="inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-accent/40 bg-accent/14 px-2.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/22"
          >
            <MonitorPlay size={12} strokeWidth={1.8} />
            {tr("打开实时浏览器接管 (noVNC)")}
          </button>
          <button
            type="button"
            disabled={disabled || (code.length > 0 && code.length < 6)}
            onClick={() => onResume(code ? `验证码：${code}，请继续` : "")}
            className="h-7 rounded-[7px] bg-amber px-3 text-[11.5px] font-semibold text-[#1c1305] hover:brightness-105 disabled:opacity-50"
          >
            <span className="inline-flex items-center gap-1"><Check size={12} />{code ? tr("提交并继续") : tr("已处理，继续")}</span>
          </button>
        </div>
        <p className="text-[10px] text-tx3">{tr("如需补充说明，可在下方输入框发送。")}</p>
      </div>
    </div>
  );
}

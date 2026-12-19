import { tr } from "@/i18n";
import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckSquare,
  Circle,
  CircleDot,
  Eye,
  EyeOff,
  HelpCircle,
  KeyRound,
  MessageSquareText,
  MonitorPlay,
  SkipForward,
  Square,
  X,
} from "lucide-react";
import { useUi } from "@/stores/ui";
import { Input } from "@/components/ui/primitives";
import type { HitlKind, HitlResumePayload, HitlSpec } from "@/lib/types";

const CUSTOM_SENTINEL = "__jinghong_custom__";

function normalizeOtp(code: string, maxLen: number) {
  return code.replace(/[^0-9a-zA-Z]/g, "").slice(0, maxLen);
}

function inferKind(hitl: HitlSpec, hasActiveBrowser: boolean): HitlKind {
  if (hitl.kind) {
    if ((hitl.kind === "choice" || hitl.kind === "multi_choice") && !(hitl.options && hitl.options.length > 0)) {
      return "input";
    }
    return hitl.kind;
  }
  if (hitl.options && hitl.options.length > 0) return "choice";
  const reason = hitl.reason || "";
  if (
    /滑块|点选|图形验证码|人机验证|turnstile|hcaptcha|recaptcha|cloudflare|扫码|二维码|passkey|支付|收银台|手动登录|浏览器.*(操作|接管|完成)|novnc/i.test(
      reason
    )
  ) {
    return "browser";
  }
  if (/短信验证码|动态码|手机验证码|邮箱验证码|6\s*位验证码|totp|authenticator|verification\s*code|\botp\b|验证码/i.test(reason)) {
    return "otp";
  }
  if (/是否确认|请确认|确认继续|是否继续|同意并继续|confirm|proceed\?/i.test(reason)) {
    return "confirm";
  }
  if (/请提供|请输入|请填写|告诉我|哪个|哪种|如何选择|选择|希望|偏好|账号|密码|手机号|地址|which|what|provide|enter|specify/i.test(reason)) {
    return "input";
  }
  return hasActiveBrowser ? "browser" : "input";
}

function defaultCardTitle(kind: HitlKind): string {
  switch (kind) {
    case "choice":
      return tr("请选择一项");
    case "multi_choice":
      return tr("请选择（可多选）");
    case "confirm":
      return tr("请确认操作");
    case "otp":
      return tr("请输入验证码");
    case "browser":
      return tr("等待浏览器人工接管");
    case "input":
    default:
      return tr("需要补充信息");
  }
}

function CardIcon({ kind }: { kind: HitlKind }) {
  switch (kind) {
    case "choice":
    case "multi_choice":
      return <HelpCircle size={14} strokeWidth={1.7} />;
    case "otp":
      return <KeyRound size={14} strokeWidth={1.7} />;
    case "browser":
      return <MonitorPlay size={14} strokeWidth={1.7} />;
    case "input":
      return <MessageSquareText size={14} strokeWidth={1.7} />;
    case "confirm":
    default:
      return <AlertTriangle size={14} strokeWidth={1.7} />;
  }
}

export function HitlCard({
  runId,
  hitl,
  browserId,
  hasActiveBrowser = false,
  onResume,
  disabled,
}: {
  runId: string;
  hitl: HitlSpec;
  browserId?: string;
  hasActiveBrowser?: boolean;
  onResume: (payload: HitlResumePayload) => void;
  disabled?: boolean;
}) {
  const kind = inferKind(hitl, hasActiveBrowser);
  const options = hitl.options ?? [];
  const allowCustom = hitl.allowCustom ?? (kind === "choice" || kind === "multi_choice");
  const allowSkip = hitl.allowSkip ?? (kind === "browser" || kind === "otp" || kind === "input");
  const showBrowser = hitl.showBrowser ?? (kind === "browser" || (hasActiveBrowser && kind === "otp"));
  const codeLen = Math.max(4, Math.min(8, hitl.codeLength ?? 6));

  const [digits, setDigits] = useState<string[]>(() => Array(codeLen).fill(""));
  const otpRefs = useRef<Array<HTMLInputElement | null>>([]);
  const customInputRef = useRef<HTMLInputElement | null>(null);

  const [selectedSingle, setSelectedSingle] = useState<string>(() => {
    const rec = options.find((o) => o.recommended);
    return rec ? rec.value : "";
  });
  const [selectedMulti, setSelectedMulti] = useState<string[]>(() =>
    options.filter((o) => o.recommended).map((o) => o.value)
  );
  const [customChecked, setCustomChecked] = useState(false);
  const [customText, setCustomText] = useState("");
  const [freeInput, setFreeInput] = useState("");
  const [showSecret, setShowSecret] = useState(false);

  const openStage = useUi((s) => s.openStage);

  useEffect(() => {
    setDigits(Array(codeLen).fill(""));
  }, [codeLen, hitl.at, hitl.reason]);

  useEffect(() => {
    const rec = options.find((o) => o.recommended);
    setSelectedSingle(rec ? rec.value : "");
    setSelectedMulti(options.filter((o) => o.recommended).map((o) => o.value));
    setCustomChecked(false);
    setCustomText("");
    setFreeInput("");
    setShowSecret(false);
  }, [hitl.at, hitl.reason, hitl.kind, hitl.title]);

  const setOtpAt = (i: number, v: string) => {
    const cleaned = normalizeOtp(v, codeLen);
    if (cleaned.length > 1) {
      // Handle multi-char SMS/OS one-time-code autofill or overwriting a filled box.
      setDigits((cur) => {
        const next = [...cur];
        if (cleaned.length >= codeLen || i === 0) {
          for (let j = 0; j < codeLen; j += 1) next[j] = cleaned[j] || "";
        } else {
          // Single-box overwrite: take the newly typed trailing character.
          next[i] = cleaned.slice(-1);
        }
        return next;
      });
      if (cleaned.length >= codeLen || i === 0) {
        otpRefs.current[Math.min(cleaned.length, codeLen - 1)]?.focus();
      } else if (i < codeLen - 1) {
        otpRefs.current[i + 1]?.focus();
      }
      return;
    }
    setDigits((cur) => {
      const next = [...cur];
      next[i] = cleaned;
      return next;
    });
    if (cleaned && i < codeLen - 1) otpRefs.current[i + 1]?.focus();
  };

  const onOtpPaste = (e: React.ClipboardEvent<HTMLDivElement>) => {
    const text = normalizeOtp(e.clipboardData.getData("text"), codeLen);
    if (!text) return;
    e.preventDefault();
    const next = Array(codeLen).fill("");
    text.split("").forEach((ch, i) => {
      next[i] = ch;
    });
    setDigits(next);
    otpRefs.current[Math.min(text.length, codeLen - 1)]?.focus();
  };

  const otpCode = digits.join("");
  const title = hitl.title || defaultCardTitle(kind);
  const isAccentCard = kind === "choice" || kind === "multi_choice" || kind === "input";

  const submitChoice = () => {
    if (disabled) return;
    if (kind === "choice") {
      if (selectedSingle === CUSTOM_SENTINEL) {
        const val = customText.trim();
        if (!val) return;
        onResume({
          action: "submit",
          custom_text: val,
          note: `自定义选择：${val}`,
        });
        return;
      }
      const opt = options.find((o) => o.value === selectedSingle);
      if (!opt) return;
      onResume({
        action: "submit",
        selected: [opt.value],
        note: opt.label === opt.value ? `选择：${opt.label}` : `选择：${opt.label} (${opt.value})`,
      });
      return;
    }
    if (kind === "multi_choice") {
      const chosenOpts = options.filter((o) => selectedMulti.includes(o.value));
      const customVal = customChecked ? customText.trim() : "";
      if (!chosenOpts.length && !customVal) return;
      const parts: string[] = [];
      if (chosenOpts.length) parts.push(`选择：${chosenOpts.map((o) => o.label).join("、")}`);
      if (customVal) parts.push(`其他：${customVal}`);
      onResume({
        action: "submit",
        selected: chosenOpts.map((o) => o.value),
        ...(customVal ? { custom_text: customVal } : {}),
        note: parts.join("；"),
      });
    }
  };

  const submitFreeInput = () => {
    const val = freeInput.trim();
    if (disabled || !val) return;
    onResume({ action: "submit", custom_text: val, note: val });
  };

  const submitOtp = () => {
    if (disabled) return;
    if (!showBrowser && otpCode.length < 4) return;
    if (otpCode.length > 0 && otpCode.length < 4) return;
    onResume({
      action: "submit",
      ...(otpCode ? { custom_text: otpCode } : {}),
      note: otpCode ? `验证码：${otpCode}，请继续` : "已在浏览器完成验证，请继续",
    });
  };

  const canSubmitChoice =
    kind === "choice"
      ? selectedSingle === CUSTOM_SENTINEL
        ? customText.trim().length > 0
        : Boolean(selectedSingle)
      : selectedMulti.length > 0 || (customChecked && customText.trim().length > 0);

  return (
    <div
      data-hitl-card
      data-hitl-kind={kind}
      className={
        isAccentCard
          ? "my-3 overflow-hidden rounded-[10px] border border-accent/35 bg-[linear-gradient(180deg,rgba(126,139,240,.10),rgba(126,139,240,.02))]"
          : "my-3 overflow-hidden rounded-[10px] border border-amber/32 bg-[linear-gradient(180deg,rgba(227,165,74,.09),rgba(227,165,74,.02))]"
      }
    >
      <div
        className={
          isAccentCard
            ? "flex items-center gap-2 border-b border-accent/18 px-3 py-2 text-[11.5px] font-medium text-accent"
            : "flex items-center gap-2 border-b border-amber/16 px-3 py-2 text-[11.5px] font-medium text-amber"
        }
      >
        <CardIcon kind={kind} />
        <span className="truncate">{title}</span>
      </div>

      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        <p className="whitespace-pre-wrap text-[12px] leading-relaxed text-tx [overflow-wrap:anywhere]">
          {hitl.reason}
        </p>

        {/* Single-select or multi-select options + Other/Custom input */}
        {(kind === "choice" || kind === "multi_choice") && (
          <div className="flex flex-col gap-1.5" role={kind === "choice" ? "radiogroup" : "group"}>
            {options.map((opt) => {
              const checked =
                kind === "choice" ? selectedSingle === opt.value : selectedMulti.includes(opt.value);
              return (
                <button
                  key={opt.value}
                  type="button"
                  disabled={disabled}
                  aria-pressed={checked}
                  data-hitl-option={opt.value}
                  onClick={() => {
                    if (kind === "choice") {
                      setSelectedSingle(opt.value);
                    } else {
                      setSelectedMulti((prev) =>
                        prev.includes(opt.value)
                          ? prev.filter((v) => v !== opt.value)
                          : [...prev, opt.value]
                      );
                    }
                  }}
                  className={`flex w-full items-start gap-2.5 rounded-lg border px-2.5 py-2 text-left transition-colors ${
                    checked
                      ? "border-accent/65 bg-accent/12 text-tx"
                      : "border-line bg-bg/60 text-tx2 hover:border-line-strong hover:bg-panel2"
                  }`}
                >
                  <span className={`mt-0.5 flex-none ${checked ? "text-accent" : "text-tx3"}`}>
                    {kind === "choice" ? (
                      checked ? <CircleDot size={14} /> : <Circle size={14} />
                    ) : checked ? (
                      <CheckSquare size={14} />
                    ) : (
                      <Square size={14} />
                    )}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="flex flex-wrap items-center gap-1.5 text-[12px] font-medium text-tx">
                      <span>{opt.label}</span>
                      {opt.recommended && (
                        <span className="rounded bg-accent/18 px-1.5 py-px text-[9.5px] font-medium text-accent">
                          {tr("推荐")}
                        </span>
                      )}
                    </span>
                    {opt.description && (
                      <span className="mt-0.5 block text-[10.5px] leading-snug text-tx3">
                        {opt.description}
                      </span>
                    )}
                  </span>
                </button>
              );
            })}

            {allowCustom && (
              <div
                className={`rounded-lg border transition-colors ${
                  (kind === "choice" ? selectedSingle === CUSTOM_SENTINEL : customChecked)
                    ? "border-accent/65 bg-accent/10"
                    : "border-line bg-bg/60 hover:border-line-strong"
                }`}
              >
                <button
                  type="button"
                  disabled={disabled}
                  data-hitl-option="custom"
                  onClick={() => {
                    if (kind === "choice") {
                      setSelectedSingle(CUSTOM_SENTINEL);
                      requestAnimationFrame(() => customInputRef.current?.focus());
                    } else {
                      setCustomChecked((prev) => {
                        const next = !prev;
                        if (next) requestAnimationFrame(() => customInputRef.current?.focus());
                        return next;
                      });
                    }
                  }}
                  className="flex w-full items-center gap-2.5 px-2.5 py-2 text-left text-[12px] font-medium text-tx"
                >
                  <span
                    className={`flex-none ${
                      (kind === "choice" ? selectedSingle === CUSTOM_SENTINEL : customChecked)
                        ? "text-accent"
                        : "text-tx3"
                    }`}
                  >
                    {kind === "choice" ? (
                      selectedSingle === CUSTOM_SENTINEL ? <CircleDot size={14} /> : <Circle size={14} />
                    ) : customChecked ? (
                      <CheckSquare size={14} />
                    ) : (
                      <Square size={14} />
                    )}
                  </span>
                  <span>{tr("其他（自定义输入）")}</span>
                </button>
                {(kind === "choice" ? selectedSingle === CUSTOM_SENTINEL : customChecked) && (
                  <div className="px-2.5 pb-2.5">
                    <input
                      ref={customInputRef}
                      type="text"
                      value={customText}
                      disabled={disabled}
                      placeholder={hitl.placeholder || tr("请输入自定义选项或说明…")}
                      onChange={(e) => setCustomText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === "Enter" && !e.shiftKey) {
                          e.preventDefault();
                          submitChoice();
                        }
                      }}
                      className="h-8 max-sm:h-9 w-full min-w-0 rounded-[7px] border border-line-strong bg-bg px-2.5 text-[12px] text-tx outline-none transition-[border-color,box-shadow] placeholder:text-tx3 hover:border-accent/35 focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)] disabled:cursor-not-allowed disabled:opacity-50"
                    />
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {/* Free-text / secret input */}
        {kind === "input" && (
          <div className="flex items-center gap-1.5">
            <div className="relative min-w-0 flex-1">
              <Input
                type={hitl.secret && !showSecret ? "password" : "text"}
                value={freeInput}
                disabled={disabled}
                placeholder={hitl.placeholder || tr("请输入回复内容…")}
                onChange={(e) => setFreeInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    submitFreeInput();
                  }
                }}
                className="h-8 max-sm:h-9 pr-8"
              />
              {hitl.secret && (
                <button
                  type="button"
                  aria-label={showSecret ? tr("隐藏内容") : tr("显示内容")}
                  onClick={() => setShowSecret((v) => !v)}
                  className="absolute right-1.5 top-1/2 grid h-6 w-6 -translate-y-1/2 place-items-center rounded text-tx3 hover:text-tx"
                >
                  {showSecret ? <EyeOff size={13} /> : <Eye size={13} />}
                </button>
              )}
            </div>
          </div>
        )}

        {/* OTP verification code input */}
        {kind === "otp" && (
          <div className="flex flex-col gap-1.5">
            <div className="flex flex-wrap gap-1.5" onPaste={onOtpPaste}>
              {digits.map((d, i) => (
                <input
                  key={i}
                  ref={(el) => {
                    otpRefs.current[i] = el;
                  }}
                  value={d}
                  inputMode="text"
                  autoComplete={i === 0 ? "one-time-code" : "off"}
                  aria-label={tr("验证码第 {0} 位", i + 1)}
                  maxLength={codeLen}
                  disabled={disabled}
                  onChange={(e) => setOtpAt(i, e.target.value)}
                  onKeyDown={(e) => {
                    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                    if (e.key === "Backspace" && !digits[i] && i > 0) otpRefs.current[i - 1]?.focus();
                    if (e.key === "Enter" && otpCode.length >= 4) {
                      e.preventDefault();
                      submitOtp();
                    }
                  }}
                  className="block h-9 w-9 rounded-[7px] border border-line-strong bg-bg text-center font-mono text-[14px] text-tx outline-none transition-[border-color,box-shadow] hover:border-accent/35 focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)] disabled:cursor-not-allowed disabled:opacity-50"
                />
              ))}
            </div>
            <p className="text-[10px] text-tx3">
              {showBrowser
                ? tr("支持直接粘贴 4–8 位验证码，或留空表示已在浏览器手动输入。")
                : tr("支持直接粘贴 4–8 位验证码。")}
            </p>
          </div>
        )}

        {/* Optional supplementary note for confirm / browser modes */}
        {(kind === "confirm" || kind === "browser") && (
          <Input
            type="text"
            value={freeInput}
            disabled={disabled}
            placeholder={hitl.placeholder || tr("补充说明（可选）…")}
            onChange={(e) => setFreeInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                onResume({
                  action: kind === "confirm" ? "confirm" : "submit",
                  note:
                    freeInput.trim() ||
                    (kind === "confirm" ? tr("操作员已确认继续") : tr("已在浏览器完成操作，请继续")),
                });
              }
            }}
            className="h-8 max-sm:h-9 bg-bg/75"
          />
        )}

        {/* Action bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            {showBrowser && (
              <button
                type="button"
                onClick={() => openStage(browserId || "", runId)}
                className="inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-accent/40 bg-accent/14 px-2.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/22"
              >
                <MonitorPlay size={12} strokeWidth={1.8} />
                {tr("打开实时浏览器接管 (noVNC)")}
              </button>
            )}
            {kind === "confirm" && (
              <button
                type="button"
                disabled={disabled}
                onClick={() =>
                  onResume({
                    action: "cancel",
                    note: freeInput.trim() || tr("操作员取消了该操作"),
                  })
                }
                className="inline-flex h-7 items-center gap-1 rounded-[7px] border border-line-strong px-2.5 text-[11px] text-tx2 hover:border-danger/45 hover:text-danger disabled:opacity-50"
              >
                <X size={12} />
                {hitl.cancelLabel || tr("取消")}
              </button>
            )}
            {kind !== "confirm" && allowSkip && (
              <button
                type="button"
                disabled={disabled}
                onClick={() => onResume({ action: "skip", note: tr("操作员选择跳过") })}
                className="inline-flex h-7 items-center gap-1 rounded-[7px] border border-line px-2.5 text-[11px] text-tx3 hover:border-line-strong hover:text-tx disabled:opacity-50"
              >
                <SkipForward size={11} />
                {hitl.cancelLabel || tr("跳过")}
              </button>
            )}
          </div>

          <div className="flex items-center gap-1.5">
            {(kind === "choice" || kind === "multi_choice") && (
              <button
                type="button"
                disabled={disabled || !canSubmitChoice}
                onClick={submitChoice}
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-accent px-3 text-[11.5px] font-semibold text-[color:var(--btn-primary-fg)] hover:brightness-105 disabled:opacity-45"
              >
                <Check size={12} />
                {hitl.submitLabel || (kind === "multi_choice" ? tr("提交所选") : tr("确认选择"))}
              </button>
            )}

            {kind === "input" && (
              <button
                type="button"
                disabled={disabled || !freeInput.trim()}
                onClick={submitFreeInput}
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-accent px-3 text-[11.5px] font-semibold text-[color:var(--btn-primary-fg)] hover:brightness-105 disabled:opacity-45"
              >
                <Check size={12} />
                {hitl.submitLabel || tr("提交并继续")}
              </button>
            )}

            {kind === "confirm" && (
              <button
                type="button"
                disabled={disabled}
                onClick={() =>
                  onResume({
                    action: "confirm",
                    note: freeInput.trim() || tr("操作员已确认继续"),
                  })
                }
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-amber px-3 text-[11.5px] font-semibold text-[color:var(--amber-fg)] hover:brightness-105 disabled:opacity-50"
              >
                <Check size={12} />
                {hitl.submitLabel || tr("确认并继续")}
              </button>
            )}

            {kind === "otp" && (
              <button
                type="button"
                disabled={disabled || (!showBrowser ? otpCode.length < 4 : otpCode.length > 0 && otpCode.length < 4)}
                onClick={submitOtp}
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-amber px-3 text-[11.5px] font-semibold text-[color:var(--amber-fg)] hover:brightness-105 disabled:opacity-50"
              >
                <Check size={12} />
                {hitl.submitLabel || (otpCode || !showBrowser ? tr("提交验证码") : tr("已手动输入，继续"))}
              </button>
            )}

            {kind === "browser" && (
              <button
                type="button"
                disabled={disabled}
                onClick={() =>
                  onResume({
                    action: "submit",
                    note: freeInput.trim() || tr("已在浏览器完成操作，请继续"),
                  })
                }
                className="inline-flex h-7 items-center gap-1 rounded-[7px] bg-amber px-3 text-[11.5px] font-semibold text-[color:var(--amber-fg)] hover:brightness-105 disabled:opacity-50"
              >
                <Check size={12} />
                {hitl.submitLabel || tr("已处理，继续")}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

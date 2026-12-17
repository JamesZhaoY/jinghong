import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import * as React from "react";
import { cn } from "./cn";
import { BlinkingEye } from "./BlinkingEye";

type BtnVariant = "ghost" | "primary" | "danger" | "amber" | "outline";
type BtnSize = "sm" | "md" | "icon";

const variantCls: Record<BtnVariant, string> = {
  ghost: "text-tx2 hover:text-tx hover:bg-accent/10",
  primary: "bg-[linear-gradient(180deg,#8794f5,#6f7de9)] text-[#0b0c16] font-semibold hover:brightness-105",
  danger: "bg-danger text-white hover:brightness-105",
  amber: "bg-amber text-[#1c1305] font-semibold hover:brightness-105",
  outline: "border border-line-strong text-tx2 hover:text-tx hover:bg-accent/10",
};

const sizeCls: Record<BtnSize, string> = {
  sm: "h-6 px-2 text-[10.5px] rounded-md",
  md: "h-7 px-3 text-[11.5px] rounded-[7px]",
  icon: "h-[26px] w-[26px] rounded-md grid place-items-center",
};

export const Button = React.forwardRef<
  HTMLButtonElement,
  React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: BtnVariant; size?: BtnSize }
>(function Button({ className, variant = "outline", size = "md", type = "button", ...rest }, ref) {
  return (
    <button
      ref={ref}
      type={type}
      className={cn(
        "inline-flex items-center gap-1.5 transition-[background,color,border-color] duration-150 disabled:opacity-50 disabled:pointer-events-none",
        variantCls[variant],
        sizeCls[size],
        className
      )}
      {...rest}
    />
  );
});

export function IconButton({
  className,
  label,
  children,
  ...rest
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { label: string }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={cn("grid h-[26px] w-[26px] place-items-center rounded-md text-tx3 transition-colors hover:bg-accent/10 hover:text-tx", className)}
      {...rest}
    >
      {children}
    </button>
  );
}

export function Pill({
  tone = "idle",
  className,
  children,
}: {
  tone?: "ok" | "warn" | "err" | "idle" | "accent";
  className?: string;
  children: React.ReactNode;
}) {
  const map = {
    ok: "bg-teal/12 text-teal border-teal/24",
    warn: "bg-amber/13 text-amber border-amber/26",
    err: "bg-danger/12 text-danger border-danger/26",
    idle: "bg-accent/8 text-tx3 border-line",
    accent: "bg-accent/13 text-accent border-accent/25",
  } as const;
  return (
    <span className={cn("inline-flex h-[21px] items-center gap-1 rounded-md border px-2 text-[10px] font-medium whitespace-nowrap", map[tone], className)}>
      {children}
    </span>
  );
}

export function Input(props: React.InputHTMLAttributes<HTMLInputElement>) {
  const { className, ...rest } = props;
  return (
    <input
      className={cn(
        "h-[29px] w-full min-w-0 rounded-md border border-line-strong bg-bg px-2 text-[11.5px] text-tx outline-none transition-colors focus:border-accent/55",
        className
      )}
      {...rest}
    />
  );
}

export function Textarea(props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const { className, ...rest } = props;
  return (
    <textarea
      className={cn(
        "w-full resize-none rounded-md border border-line-strong bg-bg px-2 py-1.5 text-[11.5px] leading-relaxed text-tx outline-none transition-colors focus:border-accent/55",
        className
      )}
      {...rest}
    />
  );
}

export function Switch({
  on,
  onToggle,
  label,
  disabled = false,
}: {
  on: boolean;
  onToggle: () => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-disabled={disabled || undefined}
      aria-label={label}
      disabled={disabled}
      onClick={() => {
        if (!disabled) onToggle();
      }}
      className={cn(
        "relative h-[17px] w-[30px] flex-none rounded-full transition-colors disabled:opacity-55 disabled:cursor-not-allowed",
        on ? "bg-accent" : "bg-accent/20"
      )}
    >
      <span
        className={cn(
          "absolute top-[2px] h-[13px] w-[13px] rounded-full bg-white transition-[left] duration-150",
          on ? "left-[15px]" : "left-[2px]"
        )}
      />
    </button>
  );
}

/**
 * 带文字状态的开关：`off` 时灰底灰字，`on` 时强调色底+白字。
 * 纯圆点开关在深色表格里对比度太低，看不出当前状态是开还是关。
 */
export function LabeledSwitch({
  on,
  onToggle,
  label,
  onText = tr("开启"),
  offText = tr("关闭"),
}: {
  on: boolean;
  onToggle: () => void;
  label: string;
  onText?: string;
  offText?: string;
}) {
  const stateText = on ? onText : offText;
  const accessibleLabel = bilingual(`${label}：${stateText}`, `${label}: ${stateText}`);
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={accessibleLabel}
      title={accessibleLabel}
      onClick={onToggle}
      className={cn(
        "inline-flex h-[22px] flex-none items-center gap-1.5 rounded-full border px-2 text-[10px] font-semibold transition-colors",
        on
          ? "border-transparent bg-accent text-[#0b0c16] shadow-[0_0_0_1px_var(--accent)]"
          : "border-line-strong bg-panel2 text-tx3 hover:border-tx3/40 hover:text-tx2"
      )}
    >
      <BlinkingEye open={on} size={13} />
      {on ? onText : offText}
    </button>
  );
}

export function Segment<T extends string>({
  value,
  options,
  onChange,
  className,
}: {
  value: T;
  options: Array<{ value: T; label: string }>;
  onChange: (v: T) => void;
  className?: string;
}) {
  return (
    <div className={cn("inline-flex gap-1", className)}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          onClick={() => onChange(o.value)}
          aria-pressed={value === o.value}
          className={cn(
            "h-[26px] rounded-md border px-2.5 text-[11px] transition-colors",
            value === o.value
              ? "border-accent/35 bg-accent/13 text-tx"
              : "border-transparent bg-panel2 text-tx3 hover:text-tx2"
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

export function Panel({
  title,
  extra,
  children,
  className,
  bodyClassName,
}: {
  title?: React.ReactNode;
  extra?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <section className={cn("overflow-hidden rounded-[9px] border border-line bg-panel", className)}>
      {title && (
        <header className="flex flex-wrap items-center justify-between gap-1.5 border-b border-line px-2.5 py-2 text-[11px] font-semibold">
          <span className="flex-none">{title}</span>
          {extra && <span className="min-w-0 max-w-full text-[9.5px] font-normal text-tx3 [overflow-wrap:anywhere]">{extra}</span>}
        </header>
      )}
      <div className={cn("p-2.5", bodyClassName)}>{children}</div>
    </section>
  );
}

export function EmptyState({ title, desc, children }: { title: string; desc?: string; children?: React.ReactNode }) {
  return (
    <div className="grid place-items-center py-10 text-center">
      <div>
        <div className="text-[12.5px] font-medium">{title}</div>
        {desc && <p className="mt-1 max-w-[320px] text-[11px] leading-relaxed text-tx3">{desc}</p>}
        {children && <div className="mt-3">{children}</div>}
      </div>
    </div>
  );
}

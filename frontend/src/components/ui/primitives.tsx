import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import type { LucideIcon } from "lucide-react";
import * as React from "react";
import { createPortal } from "react-dom";
import { cn } from "./cn";
import { BlinkingEye } from "./BlinkingEye";
import { EmptyState as EmptyStateBase } from "./EmptyState";

function CheckSvg({ size, strokeWidth, className }: { size: number; strokeWidth: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" className={className} aria-hidden="true">
      <path d="M20 6 9 17l-5-5" />
    </svg>
  );
}

function ChevronDownSvg({ size, strokeWidth, className }: { size: number; strokeWidth: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" className={className} aria-hidden="true">
      <path d="m6 9 6 6 6-6" />
    </svg>
  );
}

function SearchSvg({ size, strokeWidth, className }: { size: number; strokeWidth: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" className={className} aria-hidden="true">
      <circle cx="11" cy="11" r="8" />
      <path d="m21 21-4.3-4.3" />
    </svg>
  );
}

type BtnVariant = "ghost" | "primary" | "danger" | "amber" | "outline";
type BtnSize = "sm" | "md" | "icon";

const variantCls: Record<BtnVariant, string> = {
  ghost: "text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx active:bg-[var(--jh-brand-soft)]",
  primary: "border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)] font-medium shadow-[var(--jh-sheen)] hover:border-[var(--jh-brand)] hover:bg-[var(--jh-brand-glow)] active:brightness-95",
  danger: "border border-transparent bg-danger text-[color:var(--jh-rose-fg)] hover:brightness-105 active:brightness-95",
  amber: "border border-transparent bg-amber text-[color:var(--amber-fg)] font-semibold hover:brightness-105 active:brightness-95",
  outline: "border border-line-strong bg-panel text-tx2 shadow-[var(--jh-sheen)] hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-brand-soft)] hover:text-tx active:bg-accent/13",
};

const sizeCls: Record<BtnSize, string> = {
  sm: "h-7 px-2.5 text-[11px] rounded-md",
  md: "h-[30px] px-3 text-[11.5px] rounded-[7px]",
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
        "inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap font-medium transition-[background,color,border-color,filter,transform] duration-150 active:translate-y-px disabled:pointer-events-none disabled:opacity-45",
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
  size = "md",
  children,
  ...rest
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { label: string; size?: "sm" | "md" }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={cn(
        "grid shrink-0 place-items-center text-tx3 transition-[background,color,border-color] duration-150 hover:bg-[var(--jh-hover)] hover:text-tx active:bg-[var(--jh-brand-soft)] disabled:pointer-events-none disabled:opacity-45",
        size === "sm" ? "h-[26px] w-[26px] rounded-md" : "h-[30px] w-[30px] rounded-[7px]",
        className
      )}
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
    <span className={cn("inline-flex h-[22px] items-center gap-1 whitespace-nowrap rounded-md border px-2 text-[10.5px] font-medium leading-none", map[tone], className)}>
      {children}
    </span>
  );
}

export function Input(props: React.InputHTMLAttributes<HTMLInputElement>) {
  const { className, ...rest } = props;
  return (
    <input
      className={cn(
        "h-[30px] max-sm:h-9 w-full min-w-0 rounded-[7px] border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)] px-2.5 text-[12px] text-tx outline-none transition-[border-color,box-shadow] placeholder:text-tx3 hover:border-[var(--jh-brand-line)] focus:border-[var(--jh-brand-line)] focus:shadow-[0_0_0_3px_var(--jh-brand-soft)] disabled:cursor-not-allowed disabled:opacity-50",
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
        "w-full min-w-0 resize-none rounded-[7px] border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)] px-2.5 py-2 text-[12px] leading-relaxed text-tx outline-none transition-[border-color,box-shadow] placeholder:text-tx3 hover:border-[var(--jh-brand-line)] focus:border-[var(--jh-brand-line)] focus:shadow-[0_0_0_3px_var(--jh-brand-soft)] disabled:cursor-not-allowed disabled:opacity-50",
        className
      )}
      {...rest}
    />
  );
}

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

const selectSizeCls = {
  xs: "h-[26px] max-sm:h-8 px-2 text-[11px] max-sm:text-[13px]",
  sm: "h-7 max-sm:h-9 px-2.5 text-[11px] max-sm:text-[13px]",
  md: "h-[30px] max-sm:h-9 px-2.5 text-[12px] max-sm:text-[14px]",
} as const;

/**
 * 统一主题化自定义下拉框（Portal 定位 + 自动上下翻转 + 超长列表搜索 + 键盘导航），
 * 替代样式割裂的浏览器原生 <select>。
 */
export function Select({
  value,
  onChange,
  options,
  placeholder,
  disabled = false,
  searchable,
  searchPlaceholder,
  ariaLabel,
  className,
  size = "md",
  mono = false,
}: {
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  placeholder?: string;
  disabled?: boolean;
  searchable?: boolean;
  searchPlaceholder?: string;
  ariaLabel?: string;
  className?: string;
  size?: keyof typeof selectSizeCls;
  mono?: boolean;
}) {
  const listboxId = React.useId();
  const [open, setOpen] = React.useState(false);
  const [query, setQuery] = React.useState("");
  const [highlightIdx, setHighlightIdx] = React.useState(-1);
  const [menuStyle, setMenuStyle] = React.useState<{
    left: number;
    width: number;
    top?: number;
    bottom?: number;
    maxHeight: number;
  } | null>(null);

  const isOpen = open && !disabled;

  React.useEffect(() => {
    if (disabled) setOpen(false);
  }, [disabled]);
  const triggerRef = React.useRef<HTMLButtonElement>(null);
  const searchRef = React.useRef<HTMLInputElement>(null);
  const listRef = React.useRef<HTMLDivElement>(null);
  const optionsRef = React.useRef(options);
  optionsRef.current = options;
  const valueRef = React.useRef(value);
  valueRef.current = value;

  const showSearch = searchable ?? options.length >= 10;

  const selected = React.useMemo(
    () => options.find((opt) => opt.value === value) ?? null,
    [options, value]
  );

  const filtered = React.useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return options;
    return options.filter(
      (opt) => opt.label.toLowerCase().includes(q) || opt.value.toLowerCase().includes(q)
    );
  }, [options, query]);

  const findNextEnabled = React.useCallback((list: SelectOption[], start: number, step: 1 | -1): number => {
    const len = list.length;
    if (!len) return -1;
    for (let i = 0; i < len; i += 1) {
      const idx = ((start + step * i) % len + len) % len;
      if (!list[idx]?.disabled) return idx;
    }
    return -1;
  }, []);

  const updatePosition = React.useCallback(() => {
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const vv = window.visualViewport;
    const vw = vv ? vv.width : window.innerWidth;
    const vvTop = vv ? vv.offsetTop : 0;
    const vvBottom = vv ? vv.offsetTop + vv.height : window.innerHeight;
    const gap = 6;
    const margin = 10;
    const menuWidth = Math.min(Math.max(rect.width, 168), vw - margin * 2);
    const left = Math.max(margin, Math.min(rect.left, vw - menuWidth - margin));
    const spaceBelow = vvBottom - rect.bottom - margin - gap;
    const spaceAbove = rect.top - vvTop - margin - gap;
    const openBelow = spaceBelow >= 180 || spaceBelow >= spaceAbove;
    const avail = Math.max(120, openBelow ? spaceBelow : spaceAbove);
    const maxHeight = Math.min(316, avail);
    setMenuStyle(
      openBelow
        ? { left, width: menuWidth, top: rect.bottom + gap, maxHeight }
        : { left, width: menuWidth, bottom: window.innerHeight - rect.top + gap, maxHeight }
    );
  }, []);

  React.useLayoutEffect(() => {
    if (!isOpen) {
      setMenuStyle(null);
      return;
    }
    updatePosition();
  }, [isOpen, updatePosition]);

  // Initialize highlight & search focus ONLY on open transitions (never on unstable parent `options` re-renders).
  React.useEffect(() => {
    if (!isOpen) {
      setQuery("");
      return;
    }
    const opts = optionsRef.current;
    const val = valueRef.current;
    const selIdx = opts.findIndex((o) => o.value === val && !o.disabled);
    const initial = selIdx >= 0 ? selIdx : findNextEnabled(opts, 0, 1);
    setHighlightIdx(initial);
    if (showSearch && !window.matchMedia?.("(pointer: coarse)").matches) {
      const raf = requestAnimationFrame(() => searchRef.current?.focus());
      return () => cancelAnimationFrame(raf);
    }
  }, [isOpen, showSearch, findNextEnabled]);

  React.useEffect(() => {
    if (!isOpen) return;
    const onResize = () => updatePosition();
    const onScroll = (event: Event) => {
      if (event.target instanceof Node && listRef.current?.contains(event.target)) return;
      updatePosition();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    window.addEventListener("resize", onResize);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("keydown", onKeyDown, true);
    window.visualViewport?.addEventListener("resize", onResize);
    window.visualViewport?.addEventListener("scroll", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("keydown", onKeyDown, true);
      window.visualViewport?.removeEventListener("resize", onResize);
      window.visualViewport?.removeEventListener("scroll", onResize);
    };
  }, [isOpen, updatePosition]);

  React.useEffect(() => {
    if (!isOpen) return;
    setHighlightIdx((idx) => {
      if (!filtered.length) return -1;
      if (idx >= 0 && idx < filtered.length && !filtered[idx]?.disabled) return idx;
      return findNextEnabled(filtered, 0, 1);
    });
  }, [isOpen, filtered, findNextEnabled]);

  React.useEffect(() => {
    if (!isOpen || highlightIdx < 0) return;
    const item = listRef.current?.children[highlightIdx] as HTMLElement | undefined;
    item?.scrollIntoView({ block: "nearest" });
  }, [isOpen, highlightIdx]);

  const pick = (opt: SelectOption) => {
    if (opt.disabled) return;
    onChange(opt.value);
    setOpen(false);
    triggerRef.current?.focus();
  };

  const handleMenuKeyDown = (event: React.KeyboardEvent) => {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (!filtered.length) return;
      setHighlightIdx((idx) => findNextEnabled(filtered, idx < 0 ? 0 : idx + 1, 1));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (!filtered.length) return;
      setHighlightIdx((idx) => findNextEnabled(filtered, idx < 0 ? filtered.length - 1 : idx - 1, -1));
    } else if (event.key === "Enter") {
      event.preventDefault();
      const target = highlightIdx >= 0 ? filtered[highlightIdx] : undefined;
      if (target && !target.disabled) pick(target);
    } else if (event.key === " " && !showSearch) {
      event.preventDefault();
      const target = highlightIdx >= 0 ? filtered[highlightIdx] : undefined;
      if (target && !target.disabled) pick(target);
    } else if (event.key === "Tab") {
      setOpen(false);
      if (showSearch) triggerRef.current?.focus();
    }
  };

  const activeOptionId =
    isOpen && highlightIdx >= 0 && highlightIdx < filtered.length && !filtered[highlightIdx]?.disabled
      ? `${listboxId}-opt-${highlightIdx}`
      : undefined;

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        role="combobox"
        aria-expanded={isOpen}
        aria-haspopup="listbox"
        aria-controls={isOpen ? listboxId : undefined}
        aria-activedescendant={!showSearch ? activeOptionId : undefined}
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => {
          if (!disabled) setOpen((v) => !v);
        }}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing || e.keyCode === 229) return;
          if (!isOpen && (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            setOpen(true);
            return;
          }
          if (isOpen) handleMenuKeyDown(e);
        }}
        className={cn(
          "inline-flex w-full min-w-0 items-center justify-between gap-1.5 rounded-[7px] border border-line-strong bg-bg text-left text-tx transition-[border-color,box-shadow,background-color] outline-none hover:border-accent/35 focus:border-accent/65 focus:shadow-[0_0_0_3px_var(--accent-soft)] disabled:pointer-events-none disabled:opacity-45",
          selectSizeCls[size],
          mono && "font-mono",
          isOpen && "border-accent/65 bg-panel",
          className
        )}
      >
        <span className={cn("min-w-0 flex-1 truncate", !selected && !value && "text-tx3")}>
          {selected ? selected.label : value || placeholder || tr("请选择")}
        </span>
        <ChevronDownSvg
          size={13}
          strokeWidth={1.8}
          className={cn("shrink-0 text-tx3 transition-transform duration-150", isOpen && "rotate-180 text-tx2")}
        />
      </button>

      {isOpen &&
        menuStyle &&
        createPortal(
          <>
            <div
              className="fixed inset-0 z-[85] cursor-default"
              onMouseDown={(e) => {
                e.preventDefault();
                setOpen(false);
              }}
              onClick={() => setOpen(false)}
            />
            <div
              onKeyDown={handleMenuKeyDown}
              style={{
                left: menuStyle.left,
                width: menuStyle.width,
                top: menuStyle.top,
                bottom: menuStyle.bottom,
                maxHeight: menuStyle.maxHeight,
              }}
              className="fixed z-[90] flex flex-col overflow-hidden rounded-lg border border-line-strong bg-[var(--jh-popover)] shadow-[var(--shadow-overlay)]"
            >
              {showSearch && (
                <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2 py-1.5">
                  <SearchSvg size={12} strokeWidth={1.8} className="shrink-0 text-tx3" />
                  <input
                    ref={searchRef}
                    type="text"
                    aria-label={searchPlaceholder || ariaLabel || tr("搜索选项…")}
                    aria-controls={listboxId}
                    aria-activedescendant={activeOptionId}
                    value={query}
                    onChange={(e) => {
                      setQuery(e.target.value);
                      setHighlightIdx(0);
                    }}
                    placeholder={searchPlaceholder || tr("搜索选项…")}
                    className="w-full min-w-0 bg-transparent text-[11px] text-tx outline-none placeholder:text-tx3"
                  />
                </div>
              )}
              <div
                ref={listRef}
                id={listboxId}
                role="listbox"
                aria-label={ariaLabel}
                className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-1"
              >
                {filtered.length === 0 ? (
                  <div className="px-2.5 py-3 text-center text-[11px] text-tx3">{tr("无匹配项")}</div>
                ) : (
                  filtered.map((opt, idx) => {
                    const isSelected = opt.value === value;
                    const isActive = idx === highlightIdx;
                    return (
                      <button
                        key={`${opt.value}-${idx}`}
                        id={`${listboxId}-opt-${idx}`}
                        type="button"
                        tabIndex={-1}
                        role="option"
                        aria-selected={isSelected}
                        aria-disabled={opt.disabled || undefined}
                        disabled={opt.disabled}
                        onMouseEnter={() => {
                          if (!opt.disabled) setHighlightIdx(idx);
                        }}
                        onMouseDown={(e) => e.preventDefault()}
                        onClick={() => pick(opt)}
                        className={cn(
                          "flex w-full items-center gap-2 rounded-md px-2 py-1.5 max-sm:py-2 text-left text-[11.5px] max-sm:text-[13px] transition-colors outline-none disabled:opacity-45",
                          mono && "font-mono text-[11px] max-sm:text-[12.5px]",
                          isSelected
                            ? "bg-accent/14 font-medium text-tx"
                            : isActive
                              ? "bg-accent/9 text-tx"
                              : "text-tx2 hover:bg-accent/8 hover:text-tx"
                        )}
                      >
                        <span className="min-w-0 flex-1 truncate" title={opt.label}>
                          {opt.label}
                        </span>
                        {isSelected && <CheckSvg size={12} strokeWidth={2} className="shrink-0 text-accent" />}
                      </button>
                    );
                  })
                )}
              </div>
            </div>
          </>,
          (typeof document !== "undefined" && (document.fullscreenElement as HTMLElement | null)) || document.body
        )}
    </>
  );
}

export function Checkbox({
  checked,
  onChange,
  label,
  tone = "accent",
  disabled = false,
  className,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: string;
  tone?: "accent" | "danger";
  disabled?: boolean;
  className?: string;
}) {
  const checkedCls =
    tone === "danger"
      ? "border-danger bg-danger text-[color:var(--jh-rose-fg)]"
      : "border-accent bg-accent text-[color:var(--btn-primary-fg)]";
  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={(e) => {
        e.stopPropagation();
        if (!disabled) onChange(!checked);
      }}
      className={cn(
        "grid h-4 w-4 shrink-0 place-items-center rounded-[4px] border transition-[background-color,border-color,box-shadow] outline-none focus-visible:ring-2 focus-visible:ring-accent/45 disabled:pointer-events-none disabled:opacity-50",
        checked ? checkedCls : "border-line-strong bg-bg hover:border-tx3/70",
        className
      )}
    >
      {checked && <CheckSvg size={11} strokeWidth={2.6} />}
    </button>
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
          "absolute top-[2px] h-[13px] w-[13px] rounded-full bg-[var(--jh-control-knob)] transition-[left] duration-150",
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
  disabled = false,
}: {
  on: boolean;
  onToggle: () => void;
  label: string;
  onText?: string;
  offText?: string;
  disabled?: boolean;
}) {
  const stateText = on ? onText : offText;
  const accessibleLabel = bilingual(`${label}：${stateText}`, `${label}: ${stateText}`);
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-disabled={disabled || undefined}
      aria-label={accessibleLabel}
      title={accessibleLabel}
      disabled={disabled}
      onClick={() => {
        if (!disabled) onToggle();
      }}
      className={cn(
        "inline-flex h-[22px] flex-none items-center gap-1.5 rounded-full border px-2 text-[10px] font-semibold transition-colors disabled:pointer-events-none disabled:opacity-50",
        on
          ? "border-transparent bg-accent text-[color:var(--btn-primary-fg)] shadow-[0_0_0_1px_var(--accent)]"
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
    <div className={cn("inline-flex max-w-full flex-wrap gap-1", className)}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          onClick={() => onChange(o.value)}
          aria-pressed={value === o.value}
          className={cn(
            "h-[26px] whitespace-nowrap rounded-md border px-2.5 text-[11px] transition-colors",
            value === o.value
              ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
              : "border-transparent bg-transparent text-[var(--jh-tx-3)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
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
    <section className={cn("jh-surface overflow-hidden rounded-[11px]", className)}>
      {title && (
        <header className="flex min-h-[42px] flex-wrap items-center justify-between gap-1.5 border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)]/55 px-3.5 py-2 text-[12px] font-semibold">
          <span
            className="min-w-0 flex-1 truncate"
            title={typeof title === "string" ? title : undefined}
          >
            {title}
          </span>
          {extra && <span className="min-w-0 max-w-full text-[9.5px] font-normal text-tx3 [overflow-wrap:anywhere]">{extra}</span>}
        </header>
      )}
      <div className={cn("p-3.5", bodyClassName)}>{children}</div>
    </section>
  );
}

export function EmptyState({
  title,
  desc,
  children,
  icon,
  compact,
  className,
}: {
  title: string;
  desc?: string;
  children?: React.ReactNode;
  icon?: LucideIcon;
  compact?: boolean;
  className?: string;
}) {
  return (
    <EmptyStateBase
      icon={icon}
      title={title}
      description={desc}
      action={children}
      compact={compact}
      className={className}
    />
  );
}

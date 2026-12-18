import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import * as React from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Search } from "lucide-react";
import { cn } from "./cn";
import { BlinkingEye } from "./BlinkingEye";

type BtnVariant = "ghost" | "primary" | "danger" | "amber" | "outline";
type BtnSize = "sm" | "md" | "icon";

const variantCls: Record<BtnVariant, string> = {
  ghost: "text-tx2 hover:text-tx hover:bg-accent/10",
  primary: "bg-[image:var(--btn-primary-bg)] text-[color:var(--btn-primary-fg)] font-semibold hover:brightness-105",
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

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

const selectSizeCls = {
  xs: "h-[24px] px-2 text-[10.5px]",
  sm: "h-[26px] px-2 text-[11px]",
  md: "h-[29px] px-2.5 text-[11.5px]",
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

  const showSearch = searchable ?? options.length >= 8;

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
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const gap = 6;
    const margin = 10;
    const menuWidth = Math.min(Math.max(rect.width, 140), vw - margin * 2);
    const left = Math.max(margin, Math.min(rect.left, vw - menuWidth - margin));
    const spaceBelow = vh - rect.bottom - margin - gap;
    const spaceAbove = rect.top - margin - gap;
    const openBelow = spaceBelow >= 180 || spaceBelow >= spaceAbove;
    const avail = Math.max(120, openBelow ? spaceBelow : spaceAbove);
    const maxHeight = Math.min(316, avail);
    setMenuStyle(
      openBelow
        ? { left, width: menuWidth, top: rect.bottom + gap, maxHeight }
        : { left, width: menuWidth, bottom: vh - rect.top + gap, maxHeight }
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
    if (showSearch) {
      const raf = requestAnimationFrame(() => searchRef.current?.focus());
      return () => cancelAnimationFrame(raf);
    }
  }, [isOpen, showSearch, findNextEnabled]);

  React.useEffect(() => {
    if (!isOpen) return;
    const onResize = () => updatePosition();
    const onScroll = (event: Event) => {
      if (event.target === listRef.current) return;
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
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("keydown", onKeyDown, true);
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
          "inline-flex w-full min-w-0 items-center justify-between gap-1.5 rounded-md border border-line-strong bg-bg text-left text-tx transition-colors outline-none hover:border-tx3/55 focus:border-accent/55 disabled:pointer-events-none disabled:opacity-50",
          selectSizeCls[size],
          mono && "font-mono",
          isOpen && "border-accent/55",
          className
        )}
      >
        <span className={cn("min-w-0 flex-1 truncate", !selected && !value && "text-tx3")}>
          {selected ? selected.label : value || placeholder || tr("请选择")}
        </span>
        <ChevronDown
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
              className="fixed z-[90] flex flex-col overflow-hidden rounded-lg border border-line-strong bg-elev shadow-[0_18px_42px_-16px_rgba(0,0,0,.65)]"
            >
              {showSearch && (
                <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2 py-1.5">
                  <Search size={12} strokeWidth={1.8} className="shrink-0 text-tx3" />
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
                          "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[11.5px] transition-colors outline-none disabled:opacity-45",
                          mono && "font-mono text-[11px]",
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
                        {isSelected && <Check size={12} strokeWidth={2} className="shrink-0 text-accent" />}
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
      ? "border-danger bg-danger text-white"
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
        "grid h-4 w-4 shrink-0 place-items-center rounded-[4px] border transition-colors outline-none disabled:pointer-events-none disabled:opacity-50",
        checked ? checkedCls : "border-line-strong bg-bg hover:border-tx3/70",
        className
      )}
    >
      {checked && <Check size={11} strokeWidth={2.6} />}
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

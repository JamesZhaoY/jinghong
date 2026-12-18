import { tr } from "@/i18n";
import * as React from "react";
import { createPortal } from "react-dom";
import { cn } from "./cn";

interface DialogProps {
  open: boolean;
  onClose?: () => void;
  title: string;
  description?: string;
  children?: React.ReactNode;
  footer?: React.ReactNode;
  width?: number;
}

export function Dialog({ open, onClose, title, description, children, footer, width = 420 }: DialogProps) {
  const ref = React.useRef<HTMLDivElement>(null);
  const onCloseRef = React.useRef(onClose);

  React.useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  React.useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current?.();
    };
    document.addEventListener("keydown", onKey);
    const first = ref.current?.querySelector<HTMLElement>(
      "input:not([disabled]),textarea:not([disabled]),select:not([disabled]),button:not([disabled])"
    );
    first?.focus();
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);

  if (!open) return null;
  return createPortal(
    <div
      className="fixed inset-0 z-[70] grid place-items-center bg-[rgba(5,6,10,.55)] p-5 backdrop-blur-[2px]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose?.();
      }}
    >
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        style={{ width: `min(${width}px,100%)` }}
        className="flex max-h-[calc(100dvh-2.5rem)] flex-col rounded-[11px] border border-line-strong bg-elev p-3.5 shadow-[0_26px_60px_-24px_rgba(0,0,0,.85)]"
      >
        <h3 className="mb-1.5 shrink-0 text-[13px] font-semibold">{title}</h3>
        {description && <p className="shrink-0 text-[11px] leading-relaxed text-tx3">{description}</p>}
        <div className="min-h-0 flex-1 overflow-y-auto pr-0.5">{children}</div>
        <div className={cn("mt-3 flex shrink-0 justify-end gap-2")}>{footer}</div>
      </div>
    </div>,
    document.body
  );
}

export function useConfirm() {
  const [state, setState] = React.useState<{
    open: boolean;
    title: string;
    text: string;
    okText: string;
    tone: "primary" | "danger";
    resolve?: (v: boolean) => void;
  }>({ open: false, title: "", text: "", okText: tr("确定"), tone: "danger" });

  const confirm = React.useCallback(
    (opts: { title: string; text?: string; okText?: string; tone?: "primary" | "danger" }) =>
      new Promise<boolean>((resolve) => {
        setState({
          open: true,
          title: opts.title,
          text: opts.text ?? "",
          okText: opts.okText ?? tr("确定"),
          tone: opts.tone ?? "danger",
          resolve,
        });
      }),
    []
  );

  const node = (
    <Dialog
      open={state.open}
      onClose={() => {
        state.resolve?.(false);
        setState((s) => ({ ...s, open: false }));
      }}
      title={state.title}
      description={state.text}
      footer={
        <>
          <button
            type="button"
            className="h-7 rounded-[7px] border border-line-strong px-3 text-[11.5px] text-tx2 hover:text-tx"
            onClick={() => {
              state.resolve?.(false);
              setState((s) => ({ ...s, open: false }));
            }}
          >
            {tr("取消")}
          </button>
          <button
            type="button"
            className={cn(
              "h-7 rounded-[7px] px-3 text-[11.5px] font-medium text-white",
              state.tone === "primary" ? "bg-accent text-[color:var(--btn-primary-fg)]" : "bg-danger"
            )}
            onClick={() => {
              state.resolve?.(true);
              setState((s) => ({ ...s, open: false }));
            }}
          >
            {state.okText}
          </button>
        </>
      }
    />
  );

  return { confirm, confirmNode: node };
}

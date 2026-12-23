import { tr } from "@/i18n";
import * as React from "react";
import { createPortal } from "react-dom";
import { Button } from "./primitives";

interface DialogProps {
  open: boolean;
  onClose?: () => void;
  title: string;
  description?: string;
  children?: React.ReactNode;
  footer?: React.ReactNode;
  width?: number;
}

const openDialogStack: string[] = [];

export function hasOpenDialog(): boolean {
  return openDialogStack.length > 0;
}

export function Dialog({ open, onClose, title, description, children, footer, width = 420 }: DialogProps) {
  const dialogId = React.useId();
  const ref = React.useRef<HTMLDivElement>(null);
  const onCloseRef = React.useRef(onClose);

  React.useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  React.useEffect(() => {
    if (!open) return;
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    openDialogStack.push(dialogId);
    const focusableSelector =
      'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (openDialogStack[openDialogStack.length - 1] !== dialogId) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onCloseRef.current?.();
        return;
      }
      if (e.key === "Tab" && ref.current) {
        const nodes = Array.from(ref.current.querySelectorAll<HTMLElement>(focusableSelector)).filter(
          (el) => el.getClientRects().length > 0
        );
        if (!nodes.length) {
          e.preventDefault();
          ref.current.focus();
          return;
        }
        const firstNode = nodes[0];
        const lastNode = nodes[nodes.length - 1];
        const cur = document.activeElement as HTMLElement | null;
        if (e.shiftKey) {
          if (!cur || cur === firstNode || !ref.current.contains(cur)) {
            e.preventDefault();
            lastNode.focus();
          }
        } else if (!cur || cur === lastNode || !ref.current.contains(cur)) {
          e.preventDefault();
          firstNode.focus();
        }
      }
    };
    document.addEventListener("keydown", onKey, true);
    const isCoarsePointer = typeof window !== "undefined" && window.matchMedia?.("(pointer: coarse)").matches;
    const first = ref.current?.querySelector<HTMLElement>(
      isCoarsePointer
        ? "button:not([disabled])"
        : "input:not([disabled]),textarea:not([disabled]),select:not([disabled]),button:not([disabled])"
    );
    if (first) first.focus();
    else ref.current?.focus();
    return () => {
      document.removeEventListener("keydown", onKey, true);
      const idx = openDialogStack.lastIndexOf(dialogId);
      if (idx >= 0) openDialogStack.splice(idx, 1);
      if (previousFocus && previousFocus.isConnected) {
        try {
          previousFocus.focus();
        } catch {
          /* ignore */
        }
      }
    };
  }, [open, dialogId]);

  if (!open) return null;
  return createPortal(
    <div
      className="fixed inset-0 z-[70] grid place-items-center bg-[var(--backdrop)] p-3 backdrop-blur-[3px] sm:p-5"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose?.();
      }}
    >
      <div
        ref={ref}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        style={{ width: `min(${width}px,100%)` }}
        className="flex max-h-[calc(100dvh-1.5rem)] flex-col overflow-hidden rounded-xl border border-line-strong bg-elev shadow-[var(--shadow-overlay)] outline-none sm:max-h-[calc(100dvh-2.5rem)]"
      >
        <header className="shrink-0 px-4 pb-3 pt-4">
          <h3 className="text-[14px] font-semibold tracking-[-0.01em] [overflow-wrap:anywhere]">{title}</h3>
          {description && <p className="mt-1 text-[11.5px] leading-relaxed text-tx3 [overflow-wrap:anywhere]">{description}</p>}
        </header>
        {children != null && <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-4">{children}</div>}
        {footer && <div className="flex shrink-0 flex-wrap justify-end gap-2 border-t border-line bg-panel/35 px-4 py-3">{footer}</div>}
      </div>
    </div>,
    (typeof document !== "undefined" && (document.fullscreenElement as HTMLElement | null)) || document.body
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
          <Button
            variant="outline"
            onClick={() => {
              state.resolve?.(false);
              setState((s) => ({ ...s, open: false }));
            }}
          >
            {tr("取消")}
          </Button>
          <Button
            variant={state.tone}
            onClick={() => {
              state.resolve?.(true);
              setState((s) => ({ ...s, open: false }));
            }}
          >
            {state.okText}
          </Button>
        </>
      }
    />
  );

  return { confirm, confirmNode: node };
}

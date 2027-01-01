import { createPortal } from "react-dom";
import { AlertCircle, CheckCircle2, WifiOff } from "lucide-react";
import { useToast } from "@/stores/toast";
import { useUi } from "@/stores/ui";

export function Toast() {
  const { message, error, action, seq, clear } = useToast();
  const banner = useUi((s) => s.banner);
  if (typeof document === "undefined") return null;

  // Keep the live-region wrappers permanently mounted so assistive technologies (VoiceOver / NVDA)
  // reliably announce incoming status/alert updates, and keep `pointer-events-none` on all
  // non-interactive containers so Topbar controls underneath remain clickable.
  return createPortal(
    <div
      data-notification-stack
      className="pointer-events-none fixed inset-x-0 top-[calc(env(safe-area-inset-top)+14px)] z-[95] flex flex-col items-center gap-2 px-3"
    >
      <div role="status" aria-live="polite" aria-atomic="true" className="flex w-full flex-col items-center gap-2">
        {banner && (
          <div
            data-system-banner
            className="flex max-w-[min(520px,100%)] items-center gap-2 rounded-lg border border-amber/40 bg-[var(--jh-popover)]/95 px-3 py-2 text-[11.5px] text-amber shadow-[var(--shadow-overlay)] backdrop-blur-md"
            style={{ animation: "toast-in 180ms ease-out" }}
          >
            <WifiOff size={13} strokeWidth={1.8} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0 break-words">{banner}</span>
          </div>
        )}
        {message && !error && (
          <div
            key={seq}
            data-system-toast
            className={`flex max-w-[min(540px,100%)] items-center gap-2.5 rounded-lg border border-line-strong bg-[var(--jh-popover)]/95 px-3 py-2 text-[11.5px] text-tx shadow-[var(--shadow-overlay)] backdrop-blur-md ${
              action ? "pointer-events-auto" : ""
            }`}
            style={{ animation: "toast-in 180ms ease-out" }}
          >
            <CheckCircle2 size={13} strokeWidth={1.9} className="shrink-0 text-accent" aria-hidden="true" />
            <span className="min-w-0 break-words">{message}</span>
            {action && (
              <button
                type="button"
                data-toast-action
                onClick={() => {
                  const fn = action.onClick;
                  clear();
                  fn();
                }}
                className="ml-1 shrink-0 rounded-md border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--jh-brand)] transition-colors hover:border-[var(--jh-brand)]"
              >
                {action.label}
              </button>
            )}
          </div>
        )}
      </div>
      <div role="alert" aria-live="assertive" aria-atomic="true" className="flex w-full flex-col items-center">
        {message && error && (
          <div
            key={seq}
            data-system-toast
            className={`flex max-w-[min(540px,100%)] items-center gap-2.5 rounded-lg border border-danger/40 bg-[var(--jh-popover)]/95 px-3 py-2 text-[11.5px] text-danger shadow-[var(--shadow-overlay)] backdrop-blur-md ${
              action ? "pointer-events-auto" : ""
            }`}
            style={{ animation: "toast-in 180ms ease-out" }}
          >
            <AlertCircle size={13} strokeWidth={1.9} className="shrink-0 text-danger" aria-hidden="true" />
            <span className="min-w-0 break-words">{message}</span>
            {action && (
              <button
                type="button"
                data-toast-action
                onClick={() => {
                  const fn = action.onClick;
                  clear();
                  fn();
                }}
                className="ml-1 shrink-0 rounded-md border border-danger/40 bg-danger/10 px-2 py-0.5 text-[11px] font-medium text-danger hover:bg-danger/20"
              >
                {action.label}
              </button>
            )}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

import { createPortal } from "react-dom";
import { AlertCircle, CheckCircle2, WifiOff } from "lucide-react";
import { useToast } from "@/stores/toast";
import { useUi } from "@/stores/ui";

export function Toast() {
  const { message, error, seq } = useToast();
  const banner = useUi((s) => s.banner);
  if (typeof document === "undefined") return null;

  // Keep the live-region wrappers permanently mounted so assistive technologies (VoiceOver / NVDA)
  // reliably announce incoming status/alert updates, and keep `pointer-events-none` on all
  // non-interactive notification pills so Topbar controls underneath remain clickable.
  return createPortal(
    <div
      data-notification-stack
      className="pointer-events-none fixed inset-x-0 top-[calc(env(safe-area-inset-top)+14px)] z-[95] flex flex-col items-center gap-2 px-3"
    >
      <div role="status" aria-live="polite" aria-atomic="true" className="flex w-full flex-col items-center gap-2">
        {banner && (
          <div
            data-system-banner
            className="flex max-w-[min(520px,100%)] items-center gap-2 rounded-lg border border-amber/40 bg-elev/95 px-3 py-2 text-[11.5px] text-amber shadow-[0_14px_30px_-14px_rgba(0,0,0,.8)] backdrop-blur-md"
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
            className="flex max-w-[min(520px,100%)] items-center gap-2 rounded-lg border border-line-strong bg-elev/95 px-3 py-2 text-[11.5px] text-tx shadow-[0_14px_30px_-14px_rgba(0,0,0,.8)] backdrop-blur-md"
            style={{ animation: "toast-in 180ms ease-out" }}
          >
            <CheckCircle2 size={13} strokeWidth={1.9} className="shrink-0 text-accent" aria-hidden="true" />
            <span className="min-w-0 break-words">{message}</span>
          </div>
        )}
      </div>
      <div role="alert" aria-live="assertive" aria-atomic="true" className="flex w-full flex-col items-center">
        {message && error && (
          <div
            key={seq}
            data-system-toast
            className="flex max-w-[min(520px,100%)] items-center gap-2 rounded-lg border border-danger/40 bg-elev/95 px-3 py-2 text-[11.5px] text-danger shadow-[0_14px_30px_-14px_rgba(0,0,0,.8)] backdrop-blur-md"
            style={{ animation: "toast-in 180ms ease-out" }}
          >
            <AlertCircle size={13} strokeWidth={1.9} className="shrink-0 text-danger" aria-hidden="true" />
            <span className="min-w-0 break-words">{message}</span>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

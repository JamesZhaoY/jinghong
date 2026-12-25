import { memo, useEffect, useRef, useState } from "react";
import { ChevronRight, Sparkles } from "lucide-react";
import { tr } from "@/i18n";
import { cn } from "@/components/ui/cn";
import { fmtMs } from "./toolMeta";

const LONG_TEXT_LIMIT = 900;
const LONG_TEXT_PREVIEW = 640;

function firstLineSnippet(text: string): string {
  const line = text
    .split(/\r?\n/)
    .map((part) => part.trim())
    .find(Boolean) ?? "";
  return line.length > 96 ? `${line.slice(0, 96)}…` : line;
}

const ReasoningElapsed = memo(function ReasoningElapsed({ startedAt }: { startedAt?: number }) {
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  useEffect(() => {
    if (!startedAt) return;
    setNowSec(Date.now() / 1000);
    const id = window.setInterval(() => {
      if (!document.hidden) setNowSec(Date.now() / 1000);
    }, 500);
    const onVis = () => {
      if (!document.hidden) setNowSec(Date.now() / 1000);
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [startedAt]);

  const elapsedMs = startedAt ? Math.max(0, (nowSec - startedAt) * 1000) : 0;
  return <>{elapsedMs >= 300 ? tr("思考中… {0}", fmtMs(elapsedMs)) : tr("思考中…")}</>;
});

export const ReasoningChain = memo(function ReasoningChain({
  text,
  streaming = false,
  startedAt,
  durationMs,
  defaultOpen = false,
  compact = false,
}: {
  text: string;
  streaming?: boolean;
  startedAt?: number;
  durationMs?: number;
  defaultOpen?: boolean;
  compact?: boolean;
}) {
  const [userToggled, setUserToggled] = useState(false);
  const [manualOpen, setManualOpen] = useState(defaultOpen);
  const [showFull, setShowFull] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);
  const scrollRafRef = useRef<number | null>(null);

  const open = userToggled ? manualOpen : streaming || defaultOpen;

  useEffect(() => {
    if (!streaming || !open) return;
    if (scrollRafRef.current !== null) return;
    scrollRafRef.current = window.requestAnimationFrame(() => {
      scrollRafRef.current = null;
      const el = bodyRef.current;
      if (!el) return;
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
      if (nearBottom) el.scrollTop = el.scrollHeight;
    });
  }, [text, streaming, open]);

  useEffect(() => () => {
    if (scrollRafRef.current !== null) {
      window.cancelAnimationFrame(scrollRafRef.current);
      scrollRafRef.current = null;
    }
  }, []);

  const trimmed = text.trim();
  if (!trimmed && !streaming) return null;

  const shownMs = durationMs ?? 0;
  const needParagraphCount = !streaming && shownMs <= 0 && !compact && Boolean(trimmed);
  const paragraphCount = needParagraphCount ? trimmed.split(/\n{2,}/).filter(Boolean).length : 0;
  const snippet = compact && !open && trimmed ? firstLineSnippet(trimmed) : "";
  const isLong = !streaming && trimmed.length > LONG_TEXT_LIMIT && !showFull;
  const displayText = isLong ? `${trimmed.slice(0, LONG_TEXT_PREVIEW).trimEnd()}…` : trimmed;

  const staticLabel = shownMs > 0
    ? tr("已思考 {0}", fmtMs(shownMs))
    : compact
      ? tr("思考过程")
      : paragraphCount > 1
        ? tr("思考过程 · {0} 段", paragraphCount)
        : tr("思考过程");

  const toggle = () => {
    setUserToggled(true);
    setManualOpen(!open);
  };

  return (
    <div className={cn(compact ? "my-1" : "my-2")}>
      <button
        type="button"
        aria-expanded={open}
        onClick={toggle}
        className={cn(
          "group flex w-full max-w-full items-center gap-1.5 rounded-md text-left transition-colors",
          compact
            ? "px-1 py-0.5 text-[11px] text-tx2 hover:bg-accent/5 hover:text-tx"
            : "px-1.5 py-1 text-[11.5px] text-tx2 hover:bg-accent/6 hover:text-tx"
        )}
      >
        <Sparkles
          size={compact ? 11 : 12}
          strokeWidth={1.8}
          aria-hidden="true"
          className={cn(
            "shrink-0",
            streaming
              ? "animate-[breath_2.2s_ease-in-out_infinite] text-accent"
              : "text-accent/75 group-hover:text-accent"
          )}
        />
        <span
          className={cn(
            "shrink-0 font-medium",
            streaming && "animate-[breath_2.2s_ease-in-out_infinite] text-accent"
          )}
        >
          {streaming ? <ReasoningElapsed startedAt={startedAt} /> : staticLabel}
        </span>
        {snippet && (
          <span className="min-w-0 flex-1 truncate text-[10.5px] font-normal text-tx3">
            · {snippet}
          </span>
        )}
        <ChevronRight
          size={12}
          strokeWidth={1.8}
          aria-hidden="true"
          className={cn(
            "shrink-0 text-tx3 transition-transform duration-150",
            !snippet && "ml-0.5",
            open && "rotate-90"
          )}
        />
      </button>

      {open && trimmed && (
        <div
          ref={bodyRef}
          data-message
          className={cn(
            "mt-1 border-l-2 pl-3 text-[11.5px] leading-[1.68] text-tx2 whitespace-pre-wrap [overflow-wrap:anywhere]",
            streaming
              ? "ml-2 max-h-[190px] overflow-auto border-accent/45"
              : "ml-2 border-accent/25"
          )}
        >
          {displayText}
          {isLong && (
            <div className="mt-1.5">
              <button
                type="button"
                onClick={() => setShowFull(true)}
                className="text-[10.5px] text-accent hover:underline"
              >
                {tr("展开完整思考（共 {0} 字）", trimmed.length)}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
});

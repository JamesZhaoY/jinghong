import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import { CheckCircle2, Loader2, RotateCcw, XCircle } from "lucide-react";
import { bilingual } from "@/i18n/locale";
import { useReviewUndoQueue, type PendingProposalDecision } from "@/stores/reviewUndoQueue";

function PendingItemCard({ item }: { item: PendingProposalDecision }) {
  const cancel = useReviewUndoQueue((s) => s.cancel);
  const [remainingSec, setRemainingSec] = useState(() =>
    Math.max(0, Math.ceil((item.commitAt - Date.now()) / 1000)),
  );

  useEffect(() => {
    const sync = () => {
      setRemainingSec(Math.max(0, Math.ceil((item.commitAt - Date.now()) / 1000)));
    };
    sync();
    const handle = window.setInterval(sync, 200);
    return () => window.clearInterval(handle);
  }, [item.commitAt]);

  const expired = remainingSec <= 0;
  const isApprove = item.action === "approve";
  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 12, scale: 0.98 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: 8, scale: 0.97 }}
      transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
      data-review-undo-card={item.proposalId}
      className="pointer-events-auto flex w-full max-w-[380px] items-center gap-2.5 rounded-xl border border-line-strong bg-[var(--jh-popover)]/95 px-3 py-2 text-[11.5px] text-tx shadow-[var(--shadow-overlay)] backdrop-blur-md"
    >
      {isApprove ? (
        <CheckCircle2 size={14} strokeWidth={1.9} className="shrink-0 text-teal" />
      ) : (
        <XCircle size={14} strokeWidth={1.9} className="shrink-0 text-danger" />
      )}
      <div className="min-w-0 flex-1">
        <div className="truncate font-medium text-tx" title={item.title || item.proposalId}>
          {isApprove ? bilingual("将批准：", "Approving: ") : bilingual("将驳回：", "Rejecting: ")}
          {item.title || item.proposalId}
        </div>
        <div className="font-mono text-[10px] tabular-nums text-tx3">
          {expired
            ? bilingual("正在提交…", "Submitting…")
            : bilingual(`${remainingSec}s 后自动提交`, `Submitting in ${remainingSec}s`)}
        </div>
      </div>
      {!expired && (
        <button
          type="button"
          data-review-undo-cancel={item.proposalId}
          onClick={() => cancel(item.proposalId)}
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] px-2 py-1 text-[11px] font-medium text-[var(--jh-brand)] transition-colors hover:border-[var(--jh-brand)]"
        >
          <RotateCcw size={11} strokeWidth={2} />
          {bilingual("撤销", "Undo")}
        </button>
      )}
    </motion.div>
  );
}

function InflightItemCard({ item }: { item: PendingProposalDecision }) {
  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 12, scale: 0.98 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      exit={{ opacity: 0, y: 8, scale: 0.97 }}
      transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
      data-review-inflight-card={item.proposalId}
      className="pointer-events-auto flex w-full max-w-[380px] items-center gap-2.5 rounded-xl border border-line-strong bg-[var(--jh-popover)]/95 px-3 py-2 text-[11.5px] text-tx2 shadow-[var(--shadow-overlay)] backdrop-blur-md"
    >
      <Loader2 size={14} strokeWidth={1.9} className="shrink-0 animate-spin text-accent" />
      <div className="min-w-0 flex-1 truncate">
        {bilingual("正在提交审核：", "Submitting: ")}
        <span className="font-medium text-tx">{item.title || item.proposalId}</span>
      </div>
    </motion.div>
  );
}

/**
 * Global floating stack for pending & in-flight review decisions.
 * Survives view switches so every concurrent approval/rejection retains its own countdown and Undo button.
 */
export function ReviewUndoTray() {
  const pendingMap = useReviewUndoQueue((s) => s.pending);
  const inflightMap = useReviewUndoQueue((s) => s.inflight);
  if (typeof document === "undefined") return null;

  const pendingList = Object.values(pendingMap).sort((a, b) => a.queuedAt - b.queuedAt);
  const inflightList = Object.values(inflightMap).sort((a, b) => a.queuedAt - b.queuedAt);
  if (pendingList.length === 0 && inflightList.length === 0) return null;

  return createPortal(
    <div
      data-review-undo-tray
      aria-live="polite"
      className="pointer-events-none fixed bottom-[calc(env(safe-area-inset-bottom)+16px)] right-4 z-[92] flex w-[min(380px,calc(100vw-24px))] flex-col items-end gap-2"
    >
      <AnimatePresence initial={false}>
        {inflightList.map((item) => (
          <InflightItemCard key={`inflight:${item.proposalId}`} item={item} />
        ))}
        {pendingList.map((item) => (
          <PendingItemCard key={`pending:${item.proposalId}`} item={item} />
        ))}
      </AnimatePresence>
    </div>,
    document.body,
  );
}

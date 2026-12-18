import { memo, useMemo, useState } from "react";
import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { computeLineDiff, type DiffLine } from "@/lib/lineDiff";
import { cn } from "./ui/cn";

function DiffRow({ line }: { line: DiffLine }) {
  const prefix = line.kind === "add" ? "+" : line.kind === "remove" ? "-" : " ";
  return (
    <div
      data-diff-line={line.kind}
      className={cn(
        "grid grid-cols-[42px_42px_18px_minmax(0,1fr)] font-mono text-[11px] leading-[1.55]",
        line.kind === "add" && "bg-teal/[0.11] text-tx",
        line.kind === "remove" && "bg-danger/[0.11] text-tx",
        line.kind === "equal" && "text-tx2",
      )}
    >
      <span className="select-none border-r border-line/50 px-1.5 text-right text-[10px] text-tx3/75">
        {line.oldLine ?? ""}
      </span>
      <span className="select-none border-r border-line/50 px-1.5 text-right text-[10px] text-tx3/75">
        {line.newLine ?? ""}
      </span>
      <span
        className={cn(
          "select-none text-center font-semibold",
          line.kind === "add" && "text-teal",
          line.kind === "remove" && "text-danger",
          line.kind === "equal" && "text-tx3/50",
        )}
      >
        {prefix}
      </span>
      <span className="whitespace-pre-wrap break-all pr-3">{line.text || " "}</span>
    </div>
  );
}

export const TextDiffView = memo(function TextDiffView({
  oldText,
  newText,
  oldLabel,
  newLabel,
  maxHeightClass = "max-h-[420px]",
}: {
  oldText: string;
  newText: string;
  oldLabel?: string;
  newLabel?: string;
  maxHeightClass?: string;
}) {
  useLocale();
  const [showAll, setShowAll] = useState(false);

  const diff = useMemo(() => computeLineDiff(oldText, newText, { contextLines: 3 }), [oldText, newText]);

  return (
    <div
      data-text-diff-view
      className="overflow-hidden rounded-[8px] border border-line bg-bg/80"
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-line bg-panel2/55 px-3 py-1.5 text-[10.5px]">
        {(oldLabel || newLabel) && (
          <div className="flex min-w-0 flex-1 items-center gap-1.5 truncate text-tx2">
            {oldLabel && <span className="truncate font-mono text-[10px] text-tx3">{oldLabel}</span>}
            {oldLabel && newLabel && <span className="text-tx3">→</span>}
            {newLabel && <span className="truncate font-mono text-[10px] text-tx">{newLabel}</span>}
          </div>
        )}
        <div className="flex shrink-0 items-center gap-1.5 font-mono text-[10px]">
          <span className="rounded border border-teal/30 bg-teal/10 px-1.5 py-px text-teal">
            +{diff.added}
          </span>
          <span className="rounded border border-danger/30 bg-danger/10 px-1.5 py-px text-danger">
            -{diff.removed}
          </span>
          {!diff.identical && diff.hasCollapsed && (
            <button
              type="button"
              onClick={() => setShowAll((v) => !v)}
              className="rounded border border-line bg-bg px-1.5 py-px font-sans text-[10px] text-tx3 hover:border-line-strong hover:text-tx"
            >
              {showAll ? tr("仅看变更") : tr("显示全部行")}
            </button>
          )}
        </div>
      </div>

      {diff.truncated && (
        <div className="border-b border-amber/30 bg-amber/10 px-3 py-1 text-[10px] text-amber">
          {tr("文本差异较大，已自动切换为块级对比以保证流畅度。")}
        </div>
      )}

      {diff.identical ? (
        <div className="px-4 py-6 text-center text-[11px] text-tx3">
          {tr("正文内容与参考版本完全一致（无行级差异）。")}
        </div>
      ) : (
        <div className={cn("overflow-auto", maxHeightClass)}>
          {showAll
            ? diff.lines.map((line, idx) => <DiffRow key={idx} line={line} />)
            : (
                <>
                  {diff.hunks.map((hunk, hIdx) => (
                    <div key={hIdx}>
                      {hunk.skippedBefore > 0 && (
                        <div className="border-y border-line/60 bg-panel2/65 px-3 py-0.5 font-mono text-[9.5px] text-tx3">
                          @@ -{hunk.oldStart} +{hunk.newStart} · {tr("折叠 {0} 行未变更内容", hunk.skippedBefore)} @@
                        </div>
                      )}
                      {hunk.lines.map((line, lIdx) => (
                        <DiffRow key={`${hIdx}-${lIdx}`} line={line} />
                      ))}
                    </div>
                  ))}
                  {diff.trailingSkipped > 0 && (
                    <div className="border-t border-line/60 bg-panel2/65 px-3 py-0.5 font-mono text-[9.5px] text-tx3">
                      @@ {tr("折叠 {0} 行未变更内容", diff.trailingSkipped)} @@
                    </div>
                  )}
                </>
              )}
        </div>
      )}
    </div>
  );
});

import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight } from "lucide-react";
import { tr } from "@/i18n";
import { cn } from "./cn";
import { Select } from "./primitives";

export interface PaginationBarProps {
  page: number;
  pageSize: number;
  total: number;
  pageSizeOptions?: number[];
  disabled?: boolean;
  onPageChange: (page: number) => void;
  onPageSizeChange?: (size: number) => void;
  className?: string;
}

function buildPageNumbers(current: number, totalPages: number): (number | "ellipsis")[] {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, i) => i + 1);
  }
  const pages: (number | "ellipsis")[] = [1];
  const left = Math.max(2, current - 1);
  const right = Math.min(totalPages - 1, current + 1);

  if (left > 2) pages.push("ellipsis");
  for (let i = left; i <= right; i++) pages.push(i);
  if (right < totalPages - 1) pages.push("ellipsis");
  pages.push(totalPages);
  return pages;
}

const navBtnCls =
  "flex h-7 w-7 items-center justify-center rounded-[6px] border border-[var(--jh-line)] bg-[var(--jh-elevated)] text-[var(--jh-tx-2)] transition-colors hover:border-[var(--jh-line-strong)] hover:text-[var(--jh-tx-1)] disabled:cursor-not-allowed disabled:opacity-35";

function positiveInt(value: number, fallback: number): number {
  return Number.isFinite(value) && value >= 1 ? Math.floor(value) : fallback;
}

export function PaginationBar({
  page,
  pageSize,
  total,
  pageSizeOptions = [8, 12, 20],
  disabled = false,
  onPageChange,
  onPageSizeChange,
  className,
}: PaginationBarProps) {
  const safeTotal = Number.isFinite(total) && total > 0 ? Math.floor(total) : 0;
  const safePageSize = positiveInt(pageSize, 1);
  const totalPages = Math.max(1, Math.ceil(safeTotal / safePageSize));
  const safePage = Math.min(Math.max(1, positiveInt(page, 1)), totalPages);
  const start = safeTotal === 0 ? 0 : (safePage - 1) * safePageSize + 1;
  const end = Math.min(safePage * safePageSize, safeTotal);
  const numbers = buildPageNumbers(safePage, totalPages);
  const sizeValues = Array.from(
    new Set(
      [...pageSizeOptions, safePageSize]
        .filter((opt) => Number.isFinite(opt) && opt >= 1)
        .map((opt) => Math.floor(opt))
    )
  ).sort((a, b) => a - b);
  const sizeOptions = sizeValues.map((opt) => ({ value: String(opt), label: String(opt) }));

  return (
    <div
      className={cn(
        "flex flex-wrap items-center justify-between gap-3 border-t border-[var(--jh-line)] bg-[var(--jh-sidebar)]/65 px-4 py-2.5 text-[11.5px] text-[var(--jh-tx-2)]",
        className
      )}
    >
      <div className="flex items-center gap-3 whitespace-nowrap">
        <span className="font-mono text-[11px] tabular-nums text-[var(--jh-tx-3)]">
          {safeTotal === 0 ? "0 / 0" : `${start}–${end}`} · {tr("共 {0} 条", safeTotal)}
        </span>

        {onPageSizeChange && sizeOptions.length > 0 && (
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-[var(--jh-tx-3)]">{tr("每页")}</span>
            <Select
              size="xs"
              mono
              disabled={disabled}
              value={String(safePageSize)}
              onChange={(value) => {
                onPageSizeChange(Number(value));
                onPageChange(1);
              }}
              options={sizeOptions}
              ariaLabel={tr("每页显示条数")}
              className="w-auto min-w-[58px] px-1.5"
            />
          </div>
        )}
      </div>

      <div className="flex items-center gap-1">
        <button
          type="button"
          disabled={disabled || safePage <= 1}
          onClick={() => onPageChange(1)}
          aria-label={tr("第一页")}
          className={cn(navBtnCls, "hidden sm:flex")}
        >
          <ChevronsLeft className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          disabled={disabled || safePage <= 1}
          onClick={() => onPageChange(safePage - 1)}
          aria-label={tr("上一页")}
          className={navBtnCls}
        >
          <ChevronLeft className="h-3.5 w-3.5" />
        </button>

        <div className="mx-0.5 hidden items-center gap-1 sm:flex">
          {numbers.map((item, idx) =>
            item === "ellipsis" ? (
              <span
                key={`e-${idx}`}
                className="flex h-7 w-6 items-center justify-center font-mono text-[11px] text-[var(--jh-tx-3)]"
              >
                …
              </span>
            ) : (
              <button
                key={item}
                type="button"
                disabled={disabled}
                aria-current={item === safePage ? "page" : undefined}
                onClick={() => onPageChange(item)}
                className={cn(
                  "flex h-7 min-w-7 items-center justify-center rounded-[6px] border px-1.5 font-mono text-[11px] tabular-nums transition-colors disabled:cursor-not-allowed disabled:opacity-35",
                  item === safePage
                    ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-semibold text-[var(--jh-brand)]"
                    : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-[var(--jh-tx-2)] hover:border-[var(--jh-line-strong)] hover:text-[var(--jh-tx-1)]"
                )}
              >
                {item}
              </button>
            )
          )}
        </div>
        <span className="px-1 font-mono text-[11px] tabular-nums text-[var(--jh-tx-2)] sm:hidden">
          {safePage} / {totalPages}
        </span>

        <button
          type="button"
          disabled={disabled || safePage >= totalPages}
          onClick={() => onPageChange(safePage + 1)}
          aria-label={tr("下一页")}
          className={navBtnCls}
        >
          <ChevronRight className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          disabled={disabled || safePage >= totalPages}
          onClick={() => onPageChange(totalPages)}
          aria-label={tr("最后一页")}
          className={cn(navBtnCls, "hidden sm:flex")}
        >
          <ChevronsRight className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>
  );
}

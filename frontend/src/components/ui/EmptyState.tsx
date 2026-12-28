import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "./cn";

export interface EmptyStateProps {
  icon?: LucideIcon;
  title: string;
  description?: string;
  action?: ReactNode;
  className?: string;
  compact?: boolean;
}

export function EmptyState({
  icon: Icon,
  title,
  description,
  action,
  className,
  compact = false,
}: EmptyStateProps) {
  return (
    <div
      className={cn(
        "flex flex-col items-center justify-center text-center",
        compact ? "px-4 py-8" : "px-6 py-12",
        className
      )}
    >
      {Icon && (
        <div className="flex h-10 w-10 items-center justify-center rounded-[10px] border border-[var(--jh-line)] bg-[var(--jh-canvas)] text-[var(--jh-tx-3)] shadow-[var(--jh-sheen)]">
          <Icon className="h-4 w-4" strokeWidth={1.7} />
        </div>
      )}
      <div className={cn("text-[13px] font-medium text-[var(--jh-tx-1)]", Icon && "mt-3")}>{title}</div>
      {description && (
        <p className="mt-1 max-w-[320px] text-[11.5px] leading-relaxed text-[var(--jh-tx-3)]">
          {description}
        </p>
      )}
      {action && <div className="mt-3.5 flex flex-wrap items-center justify-center gap-2">{action}</div>}
    </div>
  );
}

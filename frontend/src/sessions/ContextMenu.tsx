import { useEffect, useRef } from "react";
import {
  Pencil,
  Sparkles,
  Pin,
  Plus,
  Archive,
  Copy,
  ExternalLink,
  Columns2,
  Trash2,
} from "lucide-react";

export interface MenuAction {
  key: string;
  label: string;
  icon: typeof Pencil;
  danger?: boolean;
  hint?: string;
  onRun: () => void;
}

export function ContextMenu({
  x,
  y,
  actions,
  onClose,
}: {
  x: number;
  y: number;
  actions: MenuAction[];
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
        return;
      }
      if (!ref.current) return;
      const items = Array.from(ref.current.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'));
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      if (e.key === "ArrowDown") {
        e.preventDefault();
        items[(idx + 1 + items.length) % items.length]?.focus();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        items[(idx - 1 + items.length) % items.length]?.focus();
      } else if (e.key === "Home") {
        e.preventDefault();
        items[0]?.focus();
      } else if (e.key === "End") {
        e.preventDefault();
        items[items.length - 1]?.focus();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [onClose]);

  const left = Math.max(8, Math.min(x, window.innerWidth - 200));
  const estHeight = Math.min(340, actions.length * 32 + 24);
  const top = Math.max(8, Math.min(y, window.innerHeight - estHeight));

  return (
    <div
      ref={ref}
      role="menu"
      style={{ left, top }}
      className="fixed z-[60] min-w-[186px] rounded-[9px] border border-line-strong bg-[var(--jh-popover)] p-1 shadow-[var(--shadow-overlay)]"
    >
      {actions.map((a, i) => (
        <div key={a.key}>
          {(a.key === "pin" || a.key === "separate") && i > 0 && <hr className="my-1 border-line" />}
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              a.onRun();
              onClose();
            }}
            className={`flex w-full items-center gap-2 rounded-md px-2 text-left text-[11.5px] ${
              a.danger
                ? "h-7 text-tx2 hover:bg-danger/12 hover:text-danger"
                : "h-7 text-tx2 hover:bg-accent/12 hover:text-tx"
            }`}
          >
            <a.icon size={13} strokeWidth={1.7} />
            <span className="flex-1">{a.label}</span>
            {a.hint && <span className="font-mono text-[10px] text-tx3">{a.hint}</span>}
          </button>
        </div>
      ))}
    </div>
  );
}

export const icons = { Pencil, Sparkles, Pin, Plus, Archive, Copy, ExternalLink, Columns2, Trash2 };

import { tr } from "@/i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import { FileText, KeyRound, Search } from "lucide-react";
import { get } from "@/lib/api";
import type { AttachmentRef } from "@/stores/attachments";
import type { DocEntry, VaultEntry } from "@/lib/types";

type Tab = "document" | "vault";

export function ReferencePicker({ onPick, onClose, initialQuery = "", site = "", initialTab = "document" }: {
  onPick: (ref: AttachmentRef) => void;
  onClose: () => void;
  initialQuery?: string;
  site?: string;
  initialTab?: Tab;
}) {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [query, setQuery] = useState(initialQuery);
  const [docs, setDocs] = useState<DocEntry[]>([]);
  const [vault, setVault] = useState<VaultEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [active, setActive] = useState(0);
  const seq = useRef(0);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setQuery(initialQuery);
  }, [initialQuery]);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const current = ++seq.current;
      setLoading(true);
      const path = tab === "document"
        ? `/api/documents?q=${encodeURIComponent(query.trim())}`
        : `/api/vault/entries?q=${encodeURIComponent(query.trim())}`;
      const siteParam = tab === "vault" ? "&domain=" : "&site=";
      get<any>(site ? path + siteParam + encodeURIComponent(site) : path)
        .then((data) => {
          if (current !== seq.current) return;
          if (tab === "document") setDocs(data?.documents ?? []);
          else setVault(data?.entries ?? []);
        })
        .catch(() => {
          if (current === seq.current) {
            if (tab === "document") setDocs([]);
            else setVault([]);
          }
        })
        .finally(() => {
          if (current === seq.current) setLoading(false);
        });
    }, 180);
    return () => {
      seq.current++;
      window.clearTimeout(handle);
    };
  }, [tab, query, site]);

  const rows = useMemo<AttachmentRef[]>(
    () =>
      tab === "document"
        ? docs.slice(0, 20).map((doc) => ({ id: doc.id, kind: "document", label: doc.title || doc.id, detail: doc.site || doc.id }))
        : vault.slice(0, 20).map((entry) => ({
            id: entry.id,
            kind: "vault",
            label: entry.label || entry.site || entry.id,
            detail:
              entry.kind === "bank_card" && entry.card_info?.masked_number
                ? [entry.site, entry.card_info.masked_number, entry.card_info.expiry].filter(Boolean).join(" · ")
                : entry.site || entry.id,
          })),
    [tab, docs, vault],
  );

  useEffect(() => {
    setActive(0);
  }, [tab, query]);

  useEffect(() => {
    const el = listRef.current?.querySelector<HTMLElement>(`[data-row="${active}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!rows.length) return;
      const delta = event.key === "ArrowDown" ? 1 : -1;
      setActive((index) => (index + delta + rows.length) % rows.length);
      return;
    }
    if (event.key === "Enter" && !event.nativeEvent.isComposing && rows[active]) {
      event.preventDefault();
      onPick(rows[active]);
    }
  };

  return (
    <div data-picker className="w-full overflow-hidden rounded-lg border border-line-strong bg-[var(--jh-popover)] shadow-[var(--shadow-overlay)]">
      <div className="flex items-center gap-1 border-b border-line px-1.5 py-1.5">
        {site && <span className="min-w-0 flex-1 truncate px-2 text-xs text-accent">{site}</span>}
        {(["document", "vault"] as const).map((key) => (
          <button
            key={key}
            type="button"
            onClick={() => setTab(key)}
            className={`inline-flex h-[24px] items-center gap-1 rounded-md px-2 text-[10.5px] ${
              tab === key ? "bg-accent/14 text-tx" : "text-tx3 hover:text-tx2"
            }`}
          >
            {key === "document" ? <FileText size={11} strokeWidth={1.7} /> : <KeyRound size={11} strokeWidth={1.7} />}
            {tr(key === "document" ? "文档" : "密钥")}
          </button>
        ))}
      </div>
      <div className="flex items-center gap-1.5 border-b border-line px-2.5 py-1.5">
        <Search size={12} className="flex-none text-tx3" strokeWidth={1.7} />
        <input
          autoFocus={typeof window !== "undefined" && !window.matchMedia?.("(pointer: coarse)").matches}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder={tr(tab === "document" ? "搜索归档文档…" : "搜索保险库条目…")}
          className="min-h-6 max-sm:min-h-8 min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
        />
      </div>
      <div ref={listRef} className="max-h-60 overflow-auto p-1">
        {rows.map((row, index) => (
          <button
            key={row.id}
            type="button"
            data-row={index}
            onClick={() => onPick(row)}
            onMouseEnter={() => setActive(index)}
            className={`flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left ${
              index === active ? "bg-accent/10" : "hover:bg-accent/8"
            }`}
          >
            {row.kind === "vault" ? <KeyRound size={12} className="flex-none text-amber" strokeWidth={1.7} /> : <FileText size={12} className="flex-none text-accent" strokeWidth={1.7} />}
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[11px] text-tx">{row.label}</span>
              <span className="block truncate font-mono text-[9.5px] text-tx3">{row.detail}</span>
            </span>
          </button>
        ))}
        {!loading && !rows.length && (
          <p className="px-2 py-4 text-center text-[10.5px] text-tx3">
            {tr(tab === "document" ? "没有匹配的文档" : "没有匹配的条目")}
          </p>
        )}
      </div>
      <p className="border-t border-line px-2.5 py-1.5 text-[9.5px] leading-relaxed text-tx3">
        {tr("手动选择即授权本次引用；jinghong 自行调用时仍会向你申请批准。")}
      </p>
    </div>
  );
}

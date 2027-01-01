import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, FileSearch, Loader2, RefreshCw } from "lucide-react";
import { ApiError, get, listOf } from "@/lib/api";
import type { DocEvidenceLink } from "@/lib/types";
import { fmtTime } from "@/lib/format";
import { useUi } from "@/stores/ui";
import { toolMeta } from "@/chat/toolMeta";

function toolText(tool: string | undefined): string {
  const name = (tool || "").trim();
  if (!name) return "";
  const label = toolMeta(name).label;
  return label && label !== name ? `${label} (${name})` : name;
}

export function DocEvidencePanel({ docId }: { docId: string }) {
  useLocale();
  const [items, setItems] = useState<DocEvidenceLink[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);
  const seqRef = useRef(0);
  const manualToggleRef = useRef(false);

  const refresh = useCallback(() => setRefreshTick((tick) => tick + 1), []);

  useEffect(() => {
    const seq = ++seqRef.current;
    setItems([]);
    setError("");
    setLoading(false);
    if (!docId) {
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError("");
    get<{ items?: DocEvidenceLink[] }>(
      `/api/documents/${encodeURIComponent(docId)}/evidence`,
      controller.signal,
    )
      .then((data) => {
        if (seq !== seqRef.current) return;
        const parsed = Array.isArray(data?.items) ? data.items : listOf<DocEvidenceLink>(data, ["items"]);
        const cleaned = parsed
          .map((raw) => ({
            run_id: String((raw as any)?.run_id ?? "").trim(),
            evidence_id: String((raw as any)?.evidence_id ?? "").trim(),
            tool: String((raw as any)?.tool ?? "").trim(),
            created_at: Number((raw as any)?.created_at ?? 0) || 0,
          }))
          .filter((item) => item.run_id && item.evidence_id);
        setItems(cleaned);
        if (!manualToggleRef.current) setExpanded(cleaned.length > 0);
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== seqRef.current) return;
        setError(err instanceof ApiError ? err.detail : tr("关联证据读取失败"));
        setItems([]);
        if (!manualToggleRef.current) setExpanded(true);
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
    return () => controller.abort();
  }, [docId, refreshTick]);

  useEffect(() => {
    manualToggleRef.current = false;
    setExpanded(false);
  }, [docId]);

  return (
    <section
      aria-label={tr("关联证据")}
      data-doc-evidence-panel
      data-doc-id={docId}
      className="rounded-lg border border-line bg-panel2/40"
    >
      <div className="flex items-center gap-1.5 px-3 py-2">
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => {
            manualToggleRef.current = true;
            setExpanded((value) => !value);
          }}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
        >
          {expanded ? (
            <ChevronDown size={12} className="shrink-0 text-tx3" aria-hidden="true" />
          ) : (
            <ChevronRight size={12} className="shrink-0 text-tx3" aria-hidden="true" />
          )}
          <FileSearch size={13} strokeWidth={1.8} className="shrink-0 text-accent" aria-hidden="true" />
          <span className="text-[11px] font-medium text-tx">{tr("关联证据")}</span>
          <span className="rounded border border-line bg-bg/70 px-1 py-px font-mono text-[9px] text-tx3">
            {items.length}
          </span>
        </button>
        {loading && <Loader2 size={12} className="shrink-0 animate-spin text-accent" aria-hidden="true" />}
        <button
          type="button"
          aria-label={tr("刷新关联证据")}
          title={tr("刷新关联证据")}
          onClick={refresh}
          className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
        >
          <RefreshCw size={12} strokeWidth={1.8} />
        </button>
      </div>
      {expanded && (
        <div className="border-t border-line px-2.5 py-2">
          {error && (
            <div className="flex items-center gap-1.5 text-[10px] text-danger">
              <AlertTriangle size={12} className="shrink-0" aria-hidden="true" />
              <span className="min-w-0 flex-1 break-words">{error}</span>
              <button type="button" onClick={refresh} className="shrink-0 underline">
                {tr("重试")}
              </button>
            </div>
          )}
          {!error && !loading && items.length === 0 && (
            <p className="text-[10.5px] leading-relaxed text-tx3">
              {tr("暂无关联证据。可在会话检查器的证据面板中将证据关联到本文档。")}
            </p>
          )}
          {items.length > 0 && (
            <ul className="space-y-1">
              {items.map((item) => (
                <li key={`${item.run_id}-${item.evidence_id}`}>
                  <button
                    type="button"
                    title={tr("在会话中查看证据")}
                    onClick={() => useUi.getState().openEvidence(item.run_id, item.evidence_id)}
                    className="flex w-full items-center gap-2 rounded-md border border-line bg-bg/55 px-2 py-1.5 text-left transition-colors hover:border-accent/40 hover:bg-accent/6"
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block truncate font-mono text-[10px] text-tx">{item.evidence_id}</span>
                      <span className="mt-0.5 block truncate text-[9.5px] text-tx3">
                        {[toolText(item.tool), item.created_at ? fmtTime(item.created_at) : "", item.run_id]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </span>
                    <span className="shrink-0 text-[10px] font-medium text-accent">{tr("查看证据")}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

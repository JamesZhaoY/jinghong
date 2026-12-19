import { tr } from "@/i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ChevronDown, ChevronUp, Code2, ExternalLink, FileText, KeyRound, X } from "lucide-react";
import { ApiError, get, post } from "@/lib/api";
import { Input, Pill } from "@/components/ui/primitives";
import { useUi } from "@/stores/ui";
import { useEvents } from "@/stores/events";
import { toast } from "@/stores/toast";
import { DocMarkdown } from "@/docs/DocMarkdown";
import { KIND_LABEL as VAULT_KIND_LABEL } from "@/vault/vaultMeta";
import type { Turn } from "@/lib/types";

interface ProposalDetail {
  id: string;
  kind: string;
  title: string;
  site: string;
  summary: string;
  status: string;
  content_hash: string;
  has_secret?: boolean;
  secret_masked?: string;
  review_note?: string;
  target_id?: string;
  payload: Record<string, unknown>;
}

export function ProposalCard({
  runId,
  proposal,
}: {
  runId?: string;
  proposal: NonNullable<Turn["proposals"]>[number];
}) {
  const setView = useUi((s) => s.setView);
  const isResolved = useEvents((s) =>
    Boolean(runId && s.byRun[runId]?.resolvedProposalIds?.[proposal.proposalId])
  );
  const [detail, setDetail] = useState<ProposalDetail | null>(null);
  const effectiveKind = detail?.kind || proposal.kind;
  const isCred = effectiveKind === "credential";
  const isSource = effectiveKind === "source_code";
  const [loading, setLoading] = useState(false);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [rejectNote, setRejectNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const dismissedRef = useRef(false);
  const reqSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadDetail = useCallback(async (): Promise<ProposalDetail | null> => {
    const seq = ++reqSeqRef.current;
    setLoading(true);
    try {
      const res = await get<{ proposal?: ProposalDetail }>(
        `/api/proposals/${encodeURIComponent(proposal.proposalId)}`
      );
      if (!mountedRef.current || seq !== reqSeqRef.current) return null;
      if (res?.proposal) {
        if (res.proposal.status && res.proposal.status !== "pending") {
          dismissedRef.current = true;
          setDismissed(true);
          useEvents.getState().markProposalResolved(proposal.proposalId, runId);
          return res.proposal;
        }
        setDetail(res.proposal);
        return res.proposal;
      }
      return null;
    } catch (err) {
      if (!mountedRef.current || seq !== reqSeqRef.current) return null;
      if (err instanceof ApiError && err.status === 404) {
        dismissedRef.current = true;
        setDismissed(true);
        useEvents.getState().markProposalResolved(proposal.proposalId, runId);
      }
      return null;
    } finally {
      if (mountedRef.current && seq === reqSeqRef.current) setLoading(false);
    }
  }, [proposal.proposalId, runId]);

  useEffect(() => {
    reqSeqRef.current += 1;
    dismissedRef.current = false;
    setDismissed(false);
    setDetail(null);
    setPreviewOpen(false);
    setRejecting(false);
    setRejectNote("");
  }, [proposal.proposalId]);

  useEffect(() => {
    if (dismissed || isResolved) return;
    void loadDetail();
  }, [loadDetail, dismissed, isResolved, proposal.title, proposal.site, proposal.revision, proposal.contentHash]);

  useEffect(() => {
    if (dismissed || isResolved) return;
    const onChanged = () => {
      if (dismissedRef.current) return;
      void loadDetail();
    };
    window.addEventListener("jh:proposals-changed", onChanged);
    return () => window.removeEventListener("jh:proposals-changed", onChanged);
  }, [loadDetail, dismissed, isResolved]);

  if (dismissed || isResolved || (detail && detail.status !== "pending")) {
    return null;
  }

  const title = detail?.title || proposal.title || proposal.site || "—";
  const site = detail?.site || proposal.site || "";
  const summary =
    detail?.summary ||
    (typeof detail?.payload?.summary === "string"
      ? detail.payload.summary
      : typeof detail?.payload?.description === "string"
      ? detail.payload.description
      : "");
  const bodyMd = typeof detail?.payload?.body_md === "string" ? detail.payload.body_md : "";
  const sourceCode = typeof detail?.payload?.code === "string" ? detail.payload.code : "";
  const sourceFilename = typeof detail?.payload?.filename === "string" ? detail.payload.filename : "";
  const sourceLanguage = typeof detail?.payload?.language === "string" ? detail.payload.language : "";
  const paramsSchema = detail?.payload?.params_schema as
    | { params?: unknown[]; syntax_error?: string }
    | undefined;
  const detectedParams = Array.isArray(paramsSchema?.params) ? paramsSchema.params.length : 0;
  const sourceSyntaxError = typeof paramsSchema?.syntax_error === "string" ? paramsSchema.syntax_error.trim() : "";

  const handleTogglePreview = async () => {
    if (!detail && !loading) await loadDetail();
    if (mountedRef.current) setPreviewOpen((open) => !open);
  };

  const handleApprove = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const current = detail ?? (await loadDetail());
      if (current?.status && current.status !== "pending") return;
      if (!current?.content_hash) {
        toast(tr("无法获取提案校验哈希，请前往完整审核页处理"), true);
        return;
      }
      await post<{ proposal?: ProposalDetail }>(
        `/api/proposals/${encodeURIComponent(proposal.proposalId)}/approve`,
        { expected_hash: current.content_hash, note: "" }
      );
      dismissedRef.current = true;
      if (mountedRef.current) setDismissed(true);
      useEvents.getState().markProposalResolved(proposal.proposalId, runId);
      window.dispatchEvent(new Event("jh:proposals-changed"));
      toast(
        isCred
          ? tr("已批准并写入保险库")
          : isSource
          ? tr("已批准并存入源码管理")
          : tr("已批准并归档至文档库")
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await loadDetail();
        toast(tr("提案内容已更新，已刷新最新内容，请核对后再批准"), true);
      } else {
        if (err instanceof ApiError && err.status === 404) {
          dismissedRef.current = true;
          if (mountedRef.current) setDismissed(true);
          useEvents.getState().markProposalResolved(proposal.proposalId, runId);
        } else if (err instanceof ApiError && err.status === 400) {
          await loadDetail();
        }
        toast(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("批准失败"), true);
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleReject = async () => {
    if (busy) return;
    const note = rejectNote.trim();
    if (!note) {
      toast(tr("请填写驳回原因"), true);
      return;
    }
    setBusy(true);
    try {
      const current = detail ?? (await loadDetail());
      if (current?.status && current.status !== "pending") return;
      await post<{ proposal?: ProposalDetail }>(
        `/api/proposals/${encodeURIComponent(proposal.proposalId)}/reject`,
        { expected_hash: current?.content_hash ?? "", note }
      );
      dismissedRef.current = true;
      if (mountedRef.current) setDismissed(true);
      useEvents.getState().markProposalResolved(proposal.proposalId, runId);
      window.dispatchEvent(new Event("jh:proposals-changed"));
      toast(tr("已驳回该提案"));
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await loadDetail();
        toast(tr("提案内容已更新，已刷新最新内容，请核对后再操作"), true);
      } else {
        if (err instanceof ApiError && err.status === 404) {
          dismissedRef.current = true;
          if (mountedRef.current) setDismissed(true);
          useEvents.getState().markProposalResolved(proposal.proposalId, runId);
        } else if (err instanceof ApiError && err.status === 400) {
          await loadDetail();
        }
        toast(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("驳回失败"), true);
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <div
      data-proposal-card={proposal.proposalId}
      className="my-3 overflow-hidden rounded-[12px] border border-line-strong bg-panel transition-colors"
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-line bg-panel2/60 px-3 py-2 text-[11.5px] font-medium">
        <Pill tone="accent">
          {isCred
            ? tr("凭据提案 · 待审核")
            : isSource
            ? tr("源码提案 · 待审核")
            : tr("文档提案 · 待审核")}
        </Pill>
        <span className="min-w-0 flex-1 truncate text-[12px] text-tx" title={title}>
          {site && !title.includes(site) ? `${site} · ${title}` : title}
        </span>
        {isSource && sourceFilename && (
          <span className="shrink-0 rounded bg-panel2 px-1.5 py-0.5 font-mono text-[10px] text-tx2">
            {sourceFilename}
          </span>
        )}
        <span className="shrink-0 font-mono text-[10px] text-tx3">{proposal.proposalId}</span>
      </div>

      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        {summary && <p className="text-[11.5px] leading-relaxed text-tx2">{summary}</p>}

        {previewOpen && (
          <div className="max-h-[260px] overflow-auto rounded-[9px] border border-line bg-bg px-3 py-2.5 text-[12px]">
            {loading && !detail ? (
              <p className="text-[11px] text-tx3">{tr("正在读取提案内容…")}</p>
            ) : isCred ? (
              <dl className="grid grid-cols-[76px_minmax(0,1fr)] gap-x-2 gap-y-1.5 text-[11px]">
                <dt className="text-tx3">{tr("站点")}</dt>
                <dd className="truncate font-mono text-tx">{site || "—"}</dd>
                <dt className="text-tx3">{tr("类型")}</dt>
                <dd className="font-mono text-tx">
                  {VAULT_KIND_LABEL[String(detail?.payload?.kind || "account")] ?? String(detail?.payload?.kind || "account")}
                </dd>
                {String(detail?.payload?.kind || "") === "bank_card" ? (
                  <>
                    <dt className="text-tx3">{tr("持卡人")}</dt>
                    <dd className="truncate font-mono text-tx">{String(detail?.payload?.account || "—")}</dd>
                    <dt className="text-tx3">{tr("银行卡")}</dt>
                    <dd className="font-mono text-amber">{detail?.secret_masked || "•••• •••• •••• ••••"}</dd>
                  </>
                ) : (
                  <>
                    <dt className="text-tx3">{tr("账号标识")}</dt>
                    <dd className="truncate font-mono text-tx">{String(detail?.payload?.account || "—")}</dd>
                    <dt className="text-tx3">{tr("密钥值")}</dt>
                    <dd className="font-mono text-amber">{detail?.secret_masked || "••••••••"}</dd>
                  </>
                )}
                {typeof detail?.payload?.note === "string" && detail.payload.note.trim() && (
                  <>
                    <dt className="text-tx3">{tr("备注")}</dt>
                    <dd className="text-tx2">{detail.payload.note}</dd>
                  </>
                )}
              </dl>
            ) : isSource ? (
              <div className="flex flex-col gap-2">
                <div className="flex flex-wrap items-center gap-1.5 text-[10.5px] text-tx3">
                  {sourceFilename && <Pill tone="idle">{sourceFilename}</Pill>}
                  {sourceLanguage && <Pill tone="idle">{sourceLanguage}</Pill>}
                  {sourceSyntaxError ? (
                    <Pill tone="err">{sourceSyntaxError}</Pill>
                  ) : (
                    <Pill tone="ok">{tr("已识别 {0} 个参数", detectedParams)}</Pill>
                  )}
                </div>
                <pre className="overflow-auto rounded-md border border-line bg-panel p-2.5 font-mono text-[11px] leading-[1.55] text-tx">
                  {sourceCode || tr("（源码为空）")}
                </pre>
              </div>
            ) : bodyMd.trim() ? (
              <DocMarkdown text={bodyMd} />
            ) : (
              <p className="text-[11px] text-tx3">{tr("暂无可预览正文，可点击前往完整审核页查看。")}</p>
            )}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => void handleTogglePreview()}
            className="inline-flex h-[27px] items-center gap-1 rounded-[7px] border border-line-strong bg-panel2 px-2.5 text-[11px] text-tx2 transition-colors hover:bg-elev hover:text-tx"
          >
            {isCred ? (
              <KeyRound size={11} strokeWidth={1.7} />
            ) : isSource ? (
              <Code2 size={11} strokeWidth={1.7} />
            ) : (
              <FileText size={11} strokeWidth={1.7} />
            )}
            <span>{previewOpen ? tr("收起预览") : tr("原地预览")}</span>
            {previewOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          </button>

          <button
            type="button"
            className="inline-flex h-[27px] items-center gap-1 rounded-[7px] border border-line-strong bg-panel2 px-2 text-[11px] text-tx2 transition-colors hover:bg-elev hover:text-tx"
            onClick={() => setView("review")}
          >
            <span>{tr("完整审核页")}</span>
            <ExternalLink size={11} strokeWidth={1.7} />
          </button>

          <span className="flex-1" />

          <button
            type="button"
            disabled={busy}
            onClick={() => setRejecting((v) => !v)}
            className="inline-flex h-[27px] items-center gap-1 rounded-[7px] border border-danger/35 bg-danger/10 px-2.5 text-[11px] font-medium text-danger transition-colors hover:bg-danger/16 disabled:opacity-50"
          >
            <X size={12} strokeWidth={1.9} />
            {tr("驳回")}
          </button>
          <button
            type="button"
            disabled={busy || loading}
            onClick={() => void handleApprove()}
            className="inline-flex h-[27px] items-center gap-1 rounded-[7px] bg-teal px-2.5 text-[11px] font-semibold text-[color:var(--teal-fg)] transition-all hover:brightness-106 disabled:opacity-50"
          >
            <Check size={12} strokeWidth={2.1} />
            {busy ? tr("处理中…") : tr("批准写入")}
          </button>
        </div>

        {rejecting && (
          <div className="flex flex-wrap items-center gap-1.5 border-t border-dashed border-line pt-2">
            <Input
              type="text"
              value={rejectNote}
              onChange={(e) => setRejectNote(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === "Enter") {
                  e.preventDefault();
                  void handleReject();
                }
              }}
              placeholder={tr("输入驳回原因（必填）…")}
              className="h-[28px] min-w-[160px] flex-1 text-[11px] focus:border-danger/60 focus:shadow-[0_0_0_3px_var(--red-soft)]"
            />
            <button
              type="button"
              disabled={busy || !rejectNote.trim()}
              onClick={() => void handleReject()}
              className="h-[28px] shrink-0 rounded-md border border-danger/40 bg-danger/14 px-2.5 text-[11px] font-medium text-danger hover:bg-danger/22 disabled:opacity-45"
            >
              {tr("确认驳回")}
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setRejecting(false)}
              className="h-[28px] shrink-0 rounded-md border border-line-strong px-2 text-[11px] text-tx3 hover:text-tx"
            >
              {tr("取消")}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

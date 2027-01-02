import { tr } from "@/i18n";
import { bilingual, useLocale } from "@/i18n/locale";
import { memo, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, Check, Code2, Copy, Download, FileText, FolderGit2, GitBranch, KeyRound, Loader2, Mail, Sparkles, Tag, X } from "lucide-react";
import { post } from "@/lib/api";
import { copyText, fmtTime } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useRuns } from "@/stores/runs";
import { Markdown } from "./markdown";
import { HitlCard } from "./HitlCard";
import { MiniBrowserCard } from "./MiniBrowserCard";
import { ReferenceCard } from "./ReferenceCard";
import { ProposalCard } from "./ProposalCard";
import { ReasoningChain } from "./ReasoningChain";
import { ProcessTimeline, usePartitionedSteps } from "./ProcessTimeline";
import { WorkflowPlanCard } from "./WorkflowPlanCard";
import { DeliverySummaryCard } from "./DeliverySummaryCard";
import { useEvents } from "@/stores/events";
import { useUi } from "@/stores/ui";
import type { ChatAttachment, ChatReference, TurnStep } from "@/lib/types";
import type { TurnView } from "./eventsView";

const EMPTY_TURN_STEPS: TurnStep[] = [];

function fmtAttachmentSize(bytes: number): string {
  if (!bytes || bytes < 1024) return `${Math.max(0, bytes)}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

function CopyMessageButton({
  text,
  label,
  revealOnHover = false,
  className = "",
}: {
  text: string;
  label: string;
  revealOnHover?: boolean;
  className?: string;
}) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | undefined>(undefined);

  useEffect(() => {
    return () => {
      if (timerRef.current !== undefined) window.clearTimeout(timerRef.current);
    };
  }, []);

  async function onCopy() {
    const ok = await copyText(text);
    if (!ok) {
      toast(tr("复制失败"), true);
      return;
    }
    setCopied(true);
    if (timerRef.current !== undefined) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1800);
  }

  return (
    <button
      type="button"
      data-copy-message
      data-copied={copied ? "true" : undefined}
      aria-label={copied ? tr("已复制") : label}
      title={copied ? tr("已复制") : label}
      onClick={() => void onCopy()}
      className={`inline-flex h-6 items-center gap-1 rounded-md border border-transparent px-1.5 text-[10.5px] transition-[color,background-color,border-color,opacity] ${
        copied
          ? "border-teal/30 bg-teal/10 text-teal opacity-100"
          : `text-tx3 hover:border-line hover:bg-panel2 hover:text-tx ${
              revealOnHover
                ? "opacity-100 sm:opacity-0 sm:group-hover/usermsg:opacity-100 sm:group-focus-within/usermsg:opacity-100"
                : ""
            }`
      } ${className}`}
    >
      {copied ? <Check size={11.5} strokeWidth={2} /> : <Copy size={11.5} strokeWidth={1.7} />}
      <span>{copied ? tr("已复制") : tr("复制")}</span>
    </button>
  );
}

function ForkFromTurnButton({ runId, roundIndex }: { runId: string; roundIndex: number }) {
  const [forking, setForking] = useState(false);

  async function onFork() {
    if (!runId || roundIndex < 1 || forking) return;
    setForking(true);
    try {
      const res = await post<{ ok?: boolean; run?: { id?: string; title?: string } }>(
        `/api/agent/runs/${encodeURIComponent(runId)}/fork`,
        { round_index: roundIndex },
      );
      const newId = String(res?.run?.id ?? "").trim();
      if (newId) {
        void useRuns.getState().load({ force: true });
        useUi.getState().openRun(newId);
        toast(bilingual(`已从第 ${roundIndex} 轮创建分支会话`, `Branched from turn ${roundIndex}`));
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : bilingual("分支创建失败", "Could not fork run"), true);
    } finally {
      setForking(false);
    }
  }

  return (
    <button
      type="button"
      data-fork-turn={roundIndex}
      disabled={forking}
      aria-label={bilingual(`从第 ${roundIndex} 轮分支`, `Fork from turn ${roundIndex}`)}
      title={bilingual(`从第 ${roundIndex} 轮创建新分支会话`, `Branch a new conversation from turn ${roundIndex}`)}
      onClick={() => void onFork()}
      className="inline-flex h-6 items-center gap-1 rounded-md border border-transparent px-1.5 text-[10.5px] text-tx3 transition-[color,background-color,border-color] hover:border-line hover:bg-panel2 hover:text-tx disabled:opacity-60"
    >
      {forking ? (
        <Loader2 size={11.5} strokeWidth={1.8} className="animate-spin text-accent" />
      ) : (
        <GitBranch size={11.5} strokeWidth={1.7} />
      )}
      <span>{bilingual("从此轮分支", "Fork here")}</span>
    </button>
  );
}

function AttachmentStrip({ items }: { items: ChatAttachment[] }) {
  const [lightbox, setLightbox] = useState<ChatAttachment | null>(null);
  useEffect(() => {
    if (!lightbox) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setLightbox(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [lightbox]);
  const unavailableItems = items.filter((item) => Boolean(item.unavailable));
  const images = items.filter((item) => !item.unavailable && item.kind === "image");
  const files = items.filter((item) => !item.unavailable && item.kind !== "image");
  return (
    <div className="mb-2 flex flex-col gap-1.5 border-b border-line/80 pb-2" data-user-attachments>
      {unavailableItems.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {unavailableItems.map((att) => (
            <span
              key={att.id}
              data-attachment-unavailable={att.id}
              title={bilingual("原任务已删除或附件已被清理，仅保留名称记录", "Original task was deleted or upload was removed")}
              className="inline-flex h-[26px] max-w-[280px] items-center gap-1.5 rounded-md border border-amber/30 bg-amber/8 px-2 text-[10.5px] text-tx3"
            >
              <AlertTriangle size={11} className="flex-none text-amber" strokeWidth={1.8} />
              <span className="truncate line-through">{att.name}</span>
              <span className="flex-none text-[9.5px] text-amber">
                {bilingual("附件已失效", "Unavailable")}
              </span>
            </span>
          ))}
        </div>
      )}
      {images.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {images.map((img) => (
            <button
              key={img.id}
              type="button"
              data-attachment-image={img.id}
              title={`${img.name} · ${fmtAttachmentSize(img.size)}`}
              onClick={() => setLightbox(img)}
              className="group relative overflow-hidden rounded-lg border border-line-strong bg-bg/60 transition-transform hover:border-accent/60"
            >
              <img
                src={img.url}
                alt={img.name}
                loading="lazy"
                className="max-h-[140px] max-w-[200px] min-h-[56px] min-w-[56px] object-cover"
              />
              <span className="pointer-events-none absolute inset-x-0 bottom-0 truncate bg-[var(--jh-overlay-bg)] px-1.5 py-0.5 text-left font-mono text-[9px] text-[color:var(--jh-overlay-fg)] opacity-0 transition-opacity group-hover:opacity-100">
                {img.name}
              </span>
            </button>
          ))}
        </div>
      )}
      {files.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {files.map((file) => {
            const dlHref = file.url.startsWith("/api/agent/uploads/")
              ? `${file.url}?download=1`
              : file.url;
            return (
              <a
                key={file.id}
                href={dlHref}
                download={file.name}
                data-attachment-file={file.id}
                title={`${file.name} · ${fmtAttachmentSize(file.size)}`}
                className="inline-flex h-[26px] max-w-[260px] items-center gap-1.5 rounded-md border border-line-strong bg-panel2/90 px-2 text-[11px] text-tx transition-colors hover:border-accent/55 hover:bg-accent/10"
              >
                <FileText size={12} className="flex-none text-accent" strokeWidth={1.8} />
                <span className="truncate font-medium">{file.name}</span>
                <span className="flex-none font-mono text-[9.5px] text-tx3">{fmtAttachmentSize(file.size)}</span>
                <Download size={10} className="flex-none text-tx3" strokeWidth={1.8} />
              </a>
            );
          })}
        </div>
      )}
      {lightbox && typeof document !== "undefined" && createPortal(
        <div
          role="dialog"
          aria-modal="true"
          aria-label={lightbox.name}
          className="fixed inset-0 z-[80] grid place-items-center bg-[var(--backdrop)] p-4 backdrop-blur-[3px]"
          onClick={() => setLightbox(null)}
        >
          <div
            className="relative flex max-h-[90dvh] max-w-[92vw] flex-col overflow-hidden rounded-xl border border-line-strong bg-[var(--jh-popover)] shadow-[var(--shadow-overlay)]"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between gap-3 border-b border-line px-3 py-2 text-[11.5px]">
              <span className="truncate font-medium text-tx">{lightbox.name}</span>
              <div className="flex items-center gap-1.5">
                <a
                  href={lightbox.url.startsWith("/api/agent/uploads/") ? `${lightbox.url}?download=1` : lightbox.url}
                  download={lightbox.name}
                  className="inline-flex h-6 items-center gap-1 rounded-md border border-line-strong px-2 text-[10.5px] text-tx2 hover:text-tx"
                >
                  <Download size={11} />
                  {tr("下载")}
                </a>
                <button
                  type="button"
                  aria-label={tr("关闭预览")}
                  onClick={() => setLightbox(null)}
                  className="grid h-6 w-6 place-items-center rounded-md text-tx3 hover:bg-panel2 hover:text-tx"
                >
                  <X size={13} />
                </button>
              </div>
            </div>
            <div className="overflow-auto bg-bg p-2">
              <img
                src={lightbox.url}
                alt={lightbox.name}
                className="max-h-[78dvh] max-w-[86vw] object-contain"
              />
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
}

function ReferenceChip({ item }: { item: ChatReference }) {
  const openDocument = useUi((s) => s.openDocument);
  const openSource = useUi((s) => s.openSource);
  const openVaultEntry = useUi((s) => s.openVaultEntry);
  const setView = useUi((s) => s.setView);
  const setSettingsTab = useUi((s) => s.setSettingsTab);
  const isSkill = item.kind === "skill";
  const isRunFile = item.kind === "run_file";
  const isSource = item.kind === "source";
  const isVault = item.kind === "vault";
  const isMail = item.kind === "mail";
  const isMailTag = item.kind === "mail_tag";
  const tagText = item.tags?.length ? item.tags.map((t) => `#${t}`).join(" ") : "";
  const displayLabel = isSkill
    ? `$${(item.label || item.id).replace(/^\$/, "")}`
    : isMailTag && !item.label.startsWith("#")
      ? `#${item.label}`
      : (item.label || item.id);
  const subtitle = [item.site, item.accountMasked, tagText].filter(Boolean).join(" · ");
  const titleParts = [
    isRunFile
      ? bilingual("引用来源任务文件", "Source task file")
      : tr(isSkill ? "引用技能" : isSource ? "引用源码" : isVault ? "引用密钥" : isMail ? "引用邮箱" : isMailTag ? "引用邮箱标签" : "引用文档"),
    displayLabel,
    subtitle,
    isSkill ? "" : item.id,
  ].filter(Boolean);

  return (
    <button
      type="button"
      data-ref-chip={item.id}
      data-ref-kind={item.kind}
      title={titleParts.join(" · ")}
      onClick={() => {
        if (isSkill) {
          setSettingsTab("skills");
          setView("settings");
        } else if (isRunFile) {
          setView("space");
        } else if (isSource) {
          openSource(item.id);
        } else if (isVault) {
          openVaultEntry({ id: item.id, site: item.site, label: item.label });
        } else if (isMail || isMailTag) {
          setView("mail");
        } else {
          openDocument(item.id);
        }
      }}
      className={
        isSkill || isRunFile || isSource
          ? "inline-flex h-[24px] max-w-[280px] items-center gap-1.5 rounded-md border border-teal/35 bg-teal/10 px-2 text-[11px] text-tx transition-colors hover:border-teal/60 hover:bg-teal/16"
          : isVault || isMailTag
            ? "inline-flex h-[24px] max-w-[280px] items-center gap-1.5 rounded-md border border-amber/30 bg-amber/8 px-2 text-[11px] text-tx transition-colors hover:border-amber/55 hover:bg-amber/14"
            : "inline-flex h-[24px] max-w-[280px] items-center gap-1.5 rounded-md border border-accent/30 bg-accent/8 px-2 text-[11px] text-tx transition-colors hover:border-accent/55 hover:bg-accent/14"
      }
    >
      {isSkill ? (
        <Sparkles size={11} className="flex-none text-teal" strokeWidth={1.8} />
      ) : isRunFile ? (
        <FolderGit2 size={11} className="flex-none text-teal" strokeWidth={1.8} />
      ) : isSource ? (
        <Code2 size={11} className="flex-none text-teal" strokeWidth={1.8} />
      ) : isVault ? (
        <KeyRound size={11} className="flex-none text-amber" strokeWidth={1.8} />
      ) : isMail ? (
        <Mail size={11} className="flex-none text-accent" strokeWidth={1.8} />
      ) : isMailTag ? (
        <Tag size={11} className="flex-none text-amber" strokeWidth={1.8} />
      ) : (
        <FileText size={11} className="flex-none text-accent" strokeWidth={1.8} />
      )}
      <span className={isSkill ? "truncate font-mono font-medium text-teal" : "truncate font-medium"}>{displayLabel}</span>
      {item.site && item.site !== item.label && (
        <span className="max-w-[110px] truncate font-mono text-[10px] text-tx3">{item.site}</span>
      )}
    </button>
  );
}

export const TurnCard = memo(function TurnCard({
  turn,
  runId,
  activity,
  waiting = false,
  isLatestAssistant = false,
  allRunTools,
  roundIndex = 0,
  canFork = false,
}: {
  turn: TurnView;
  runId: string;
  activity?: "thinking" | "tools";
  waiting?: boolean;
  isLatestAssistant?: boolean;
  allRunTools?: TurnView["tools"];
  roundIndex?: number;
  canFork?: boolean;
}) {
  useLocale();
  const resuming = useEvents((state) =>
    turn.hitl || turn.reference ? Boolean(state.byRun[runId]?.resuming) : false,
  );
  const hitlBrowserId = useEvents((state) => {
    if (!turn.hitl) return "";
    if (turn.hitl.browserId) return turn.hitl.browserId;
    const previews = state.byRun[runId]?.browserPreviews;
    if (!previews) return "";
    for (const p of Object.values(previews)) {
      if (p.active) return p.browserId;
    }
    return "";
  });

  if (turn.role === "user") {
    const refs = turn.references ?? [];
    const atts = turn.attachments ?? [];
    const hasText = Boolean(turn.text.trim());
    return (
      <div className="group/usermsg flex flex-col items-end gap-1" data-user-turn>
        {(turn.steered || turn.ts > 0) && (
          <div className="flex items-center gap-1.5 px-1 text-[10.5px] text-tx3">
            {turn.steered && (
              <span className="rounded-full border border-amber/35 bg-amber/10 px-2 py-px text-[9.5px] font-medium text-amber">
                {turn.steerPending ? tr("待注入插话") : tr("运行中插话")}
              </span>
            )}
            {turn.ts > 0 && <span>{fmtTime(turn.ts)}</span>}
          </div>
        )}
        <div
          data-message
          className="max-w-[min(84%,600px)] rounded-[16px] rounded-br-[4px] border border-[var(--jh-user-bubble-line)] bg-[var(--jh-user-bubble)] px-3.5 py-2.5 text-[13.5px] leading-relaxed text-[var(--jh-tx-1)] shadow-[var(--jh-sheen)]"
        >
          {refs.length > 0 && (
            <div className="mb-2 flex flex-wrap items-center gap-1.5 border-b border-line/80 pb-2" data-user-refs>
              {refs.map((ref) => (
                <ReferenceChip key={`${ref.kind}:${ref.id}`} item={ref} />
              ))}
            </div>
          )}
          {atts.length > 0 && <AttachmentStrip items={atts} />}
          {hasText ? (
            <div className="whitespace-pre-wrap [overflow-wrap:anywhere]">{turn.text}</div>
          ) : null}
        </div>
        {hasText && (
          <div className="flex items-center px-1">
            <CopyMessageButton text={turn.text} label={tr("复制消息")} revealOnHover />
          </div>
        )}
      </div>
    );
  }

  const isLive = Boolean(activity) || waiting;
  const steps = turn.steps ?? EMPTY_TURN_STEPS;
  const hasSteps = steps.length > 0;
  const partitioned = usePartitionedSteps(steps, isLive);
  const processSteps = partitioned.processSteps;
  const finalText = hasSteps ? partitioned.finalText : turn.text;
  const lastStep = steps[steps.length - 1];
  const isStreamingReasoning = Boolean(activity && lastStep?.reasoningStreaming);
  const statusBadge = activity
    ? isStreamingReasoning
      ? tr("思考中")
      : activity === "tools"
        ? tr("执行中")
        : tr("生成中")
    : waiting
      ? tr("等待人工")
      : "";

  return (
    <div className="flex gap-2.5">
      <img
        src={`${import.meta.env.BASE_URL}logo.svg`}
        alt={tr("翩若惊鸿")}
        width={26}
        height={26}
        className="h-[26px] w-[26px] flex-none rounded-[7px]"
      />
      <div className="min-w-0 flex-1">
        <div className="mb-1.5 flex flex-wrap items-center gap-2">
          <span className="text-[11.5px] font-semibold">jinghong</span>
          {turn.ts > 0 && <span className="text-[10px] text-tx3">
            {fmtTime(turn.ts)}
          </span>}
          {statusBadge && (
            <span className={waiting && !activity ? "flex items-center gap-1 text-[10px] text-amber" : "flex items-center gap-1 text-[10px] text-accent"}>
              <span className={waiting && !activity ? "h-1 w-1 rounded-full bg-amber" : "h-1 w-1 animate-[breath_2.6s_ease-in-out_infinite] rounded-full bg-accent"} />
              {statusBadge}
            </span>
          )}
        </div>

        {isLatestAssistant && (
          <WorkflowPlanCard runId={runId} isLive={isLive} />
        )}

        {hasSteps ? (
          <ProcessTimeline
            runId={runId}
            processSteps={processSteps}
            isActive={isLive}
            activity={activity}
            hasFinalText={Boolean(finalText.trim())}
          />
        ) : (
          <>
            {turn.reasoning ? <ReasoningChain text={turn.reasoning} streaming={Boolean(activity)} /> : null}
            {activity && !turn.text.trim() && !turn.reasoning.trim() && (
              <ProcessTimeline
                runId={runId}
                processSteps={[]}
                isActive
                activity={activity}
                hasFinalText={false}
              />
            )}
          </>
        )}

        {isLatestAssistant && (
          <MiniBrowserCard runId={runId} tools={allRunTools ?? turn.tools} isLive={isLive} />
        )}

        {turn.references && turn.references.length > 0 && (
          <div className="my-2 flex flex-wrap items-center gap-1.5" data-assistant-refs>
            <span className="text-[10.5px] text-tx3">{tr("已引用")}</span>
            {turn.references.map((ref) => (
              <ReferenceChip key={`${ref.kind}:${ref.id}`} item={ref} />
            ))}
          </div>
        )}

        {finalText.trim() ? (
          <div className={hasSteps && processSteps.length > 0 ? "mt-2" : ""}>
            <div data-message>
              <Markdown text={finalText} streaming={Boolean(activity)} />
            </div>
            {!activity && (
              <div className="mt-1.5 flex flex-wrap items-center gap-1">
                <CopyMessageButton text={finalText} label={tr("复制消息")} />
                {!waiting && canFork && roundIndex > 0 && (
                  <ForkFromTurnButton runId={runId} roundIndex={roundIndex} />
                )}
              </div>
            )}
          </div>
        ) : !isLive && canFork && roundIndex > 0 ? (
          <div className="mt-1.5 flex items-center gap-1">
            <ForkFromTurnButton runId={runId} roundIndex={roundIndex} />
          </div>
        ) : null}

        {turn.hitl && (
          <HitlCard
            runId={runId}
            hitl={turn.hitl}
            browserId={hitlBrowserId}
            hasActiveBrowser={Boolean(hitlBrowserId)}
            disabled={resuming}
            onResume={(payload) => void useEvents.getState().resume(runId, payload)}
          />
        )}
        {turn.reference && <ReferenceCard runId={runId} reference={turn.reference} disabled={resuming} />}
        {turn.proposals?.map((proposal) => (
          <ProposalCard key={proposal.proposalId} runId={runId} proposal={proposal} />
        ))}
        {isLatestAssistant && !isLive && <DeliverySummaryCard runId={runId} />}
      </div>
    </div>
  );
});

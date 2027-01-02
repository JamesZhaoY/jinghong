import { tr } from "@/i18n";
import { Suspense, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type MutableRefObject } from "react";
import { createPortal } from "react-dom";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/Popover";
import {
  ArrowUp,
  Bot,
  Brain,
  Check,
  ChevronUp,
  Code2,
  CornerDownRight,
  FileText,
  FolderGit2,
  KeyRound,
  ListOrdered,
  Loader2,
  Mail,
  Paperclip,
  Pencil,
  Play,
  Plus,
  Sparkles,
  Square,
  Tag,
  X,
} from "lucide-react";
import { del, post } from "@/lib/api";
import { lazyRetry } from "@/lib/lazyRetry";
import { useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";
import { useDrafts } from "@/stores/drafts";
import { useEvents, useRunSlice } from "@/stores/events";
import { resolveEffectiveEffort, useChatProviders, useSelectedProvider } from "@/stores/chatProviders";
import { expandProviderModelOptions, filterChatProviders } from "@/stores/providersApi";
import { useAttachments, type AttachmentRef } from "@/stores/attachments";
import { useUi } from "@/stores/ui";
import { normalizeServerAttachment, useChatUploads, type PendingChatUpload } from "@/stores/uploads";
import { useMessageQueue, type QueuedMessage } from "@/stores/messageQueue";
import { FollowUpChips } from "@/chat/FollowUpChips";
import type { ReferencePickerTab } from "./ReferencePicker";
import type { Skill } from "@/knowledge/SkillsTab";
import { appendEvidenceMarker } from "@/chat/evidenceModel";
import { TokenUsagePill } from "@/chat/TokenUsagePill";
import { TaskControls } from "./TaskControls";
import { bilingual } from "@/i18n/locale";
import { SiteHint } from "@/home/SiteArchive";
import {
  getNormalizedSkills,
  MAX_SKILLS_PER_TURN,
  serializeTaskOptionsPayload,
  useTaskOptions,
  withNormalizedSkills,
  type TaskOptions,
} from "@/stores/taskOptions";
import type { ChatAttachment, ChatReference, ReferenceRef, Turn } from "@/lib/types";

interface SkillMentionState {
  start: number;
  end: number;
  query: string;
}

interface SkillPickerBridge {
  change: (value: string, caret?: number) => void;
  close: () => void;
  onKeyDown: (event: ReactKeyboardEvent<HTMLTextAreaElement>) => boolean;
}

interface SkillPickerHostProps {
  composerKey: string;
  text: string;
  available: boolean;
  canRemoveChip: boolean;
  mention: SkillMentionState | null;
  onReplaceText: (nextText: string, caret: number) => void;
  onClose: () => void;
  bridgeRef: MutableRefObject<SkillPickerBridge | null>;
}

export function detectSkillMention(value: string, caret: number): SkillMentionState | null {
  const safeCaret = Math.max(0, Math.min(value.length, caret));
  const before = value.slice(0, safeCaret);
  const match = /(^|[\s，。；、])\$([a-z0-9-]{0,64})$/i.exec(before);
  if (!match) return null;
  const start = safeCaret - match[2].length - 1;
  return { start, end: safeCaret, query: match[2] };
}

const LazyReferencePicker = lazyRetry(() =>
  import("./ReferencePicker").then((m) => ({ default: m.ReferencePicker })),
);

const LazySkillPicker = lazyRetry(() =>
  import("./SkillPicker").then((m) => ({
    default: function LazySkillPickerHost({
      composerKey,
      text,
      available,
      canRemoveChip,
      mention,
      onReplaceText,
      onClose,
      bridgeRef,
    }: SkillPickerHostProps) {
      const api = m.useSkillPicker(composerKey, text, available, onReplaceText, canRemoveChip);
      const apiRef = useRef(api);
      apiRef.current = api;
      const textRef = useRef(text);
      textRef.current = text;
      const wasOpenRef = useRef(false);

      useLayoutEffect(() => {
        bridgeRef.current = {
          change: (value, caret) => apiRef.current.change(value, caret),
          close: () => apiRef.current.close(),
          onKeyDown: (event) => apiRef.current.onKeyDown(event),
        };
        return () => {
          bridgeRef.current = null;
        };
      }, [bridgeRef]);

      useEffect(() => {
        if (mention && available) {
          apiRef.current.change(textRef.current, mention.end);
        } else {
          apiRef.current.close();
        }
      }, [composerKey, available, mention?.start, mention?.end, mention?.query]);

      useEffect(() => {
        if (wasOpenRef.current && !api.open) {
          onClose();
        }
        wasOpenRef.current = api.open;
      }, [api.open, onClose]);

      return <>{api.dropdown}</>;
    },
  })),
);

// Stable empty arrays: zustand v5 compares selector output by reference, and a fresh
// `[]` per snapshot makes React 19 re-render forever (error #185).
const EMPTY_PICKS: AttachmentRef[] = [];
const EMPTY_UPLOADS: PendingChatUpload[] = [];
const EMPTY_STEERS: Turn[] = [];
const EMPTY_QUEUE: QueuedMessage[] = [];

function fmtUploadSize(bytes: number): string {
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

function lastReference(turns?: Turn[]): ReferenceRef | undefined {
  if (!turns) return undefined;
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    if (turns[i].role === "assistant") return turns[i].reference;
  }
  return undefined;
}

function generateRunId() {
  const bytes = new Uint8Array(5);
  crypto.getRandomValues(bytes);
  return "run_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

const ComposerFollowUps = memo(function ComposerFollowUps({
  runId,
  disabled,
  onSendPrompt,
}: {
  runId: string;
  disabled: boolean;
  onSendPrompt: (prompt: string) => void;
}) {
  const runSlice = useRunSlice(runId);
  if (!runSlice) return null;
  return (
    <FollowUpChips
      runId={runId}
      status={runSlice.status}
      hasBudgetPause={Boolean(runSlice.lastBudgetMessage)}
      pendingProposals={runSlice.pendingProposals ?? 0}
      turns={runSlice.turns ?? EMPTY_STEERS}
      totalToolCalls={runSlice.toolCallsCount ?? 0}
      toolSummary={runSlice.historyWindow?.toolSummary}
      browserPreviews={runSlice.browserPreviews}
      disabled={disabled}
      onSendPrompt={onSendPrompt}
    />
  );
});

export function Composer({ runId, draftKey, folderId, setText, onStart }: {
  runId: string;
  draftKey: string;
  folderId: string;
  setText: (value: string) => void;
  onStart: (id: string) => void;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const composerBoxRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const pickerPanelRef = useRef<HTMLDivElement>(null);
  const pickerTriggerRef = useRef<HTMLButtonElement>(null);
  const providerWrapperRef = useRef<HTMLDivElement>(null);
  const providerTriggerRef = useRef<HTMLButtonElement>(null);
  const providerMenuRef = useRef<HTMLDivElement>(null);
  const effortWrapperRef = useRef<HTMLDivElement>(null);
  const effortTriggerRef = useRef<HTMLButtonElement>(null);
  const effortMenuRef = useRef<HTMLDivElement>(null);
  const composing = useRef(false);
  const [sending, setSending] = useState(false);
  const [cancellingSteerId, setCancellingSteerId] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const allProviders = useChatProviders((state) => state.providers);
  const providers = useMemo(() => filterChatProviders(allProviders), [allProviders]);
  const modelOptions = useMemo(() => expandProviderModelOptions(providers), [providers]);
  const groupedModelOptions = useMemo(() => {
    const groups: Array<{
      providerId: string;
      providerName: string;
      isDefault: boolean;
      multiModel: boolean;
      items: Array<{ option: (typeof modelOptions)[number]; flatIndex: number }>;
    }> = [];
    const byProvider = new Map<string, (typeof groups)[number]>();
    modelOptions.forEach((option, flatIndex) => {
      let grp = byProvider.get(option.providerId);
      if (!grp) {
        grp = {
          providerId: option.providerId,
          providerName: option.providerName,
          isDefault: option.isDefaultProvider,
          multiModel: false,
          items: [],
        };
        byProvider.set(option.providerId, grp);
        groups.push(grp);
      }
      grp.items.push({ option, flatIndex });
      grp.multiModel = grp.items.length > 1;
    });
    return groups;
  }, [modelOptions]);
  const effortByProvider = useChatProviders((state) => state.effortByProvider);
  const [providerId, setProviderId] = useState("");
  const [providerOpen, setProviderOpen] = useState(false);
  const [providerHighlightIdx, setProviderHighlightIdx] = useState(-1);
  const [effortOpen, setEffortOpen] = useState(false);
  const [effortDraft, setEffortDraft] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerInitialTab, setPickerInitialTab] = useState<ReferencePickerTab>("document");
  const [referenceSite, setReferenceSite] = useState<{site: string; vault: boolean}>();
  useEffect(() => {
    if (!pickerOpen) {
      setReferenceSite(undefined);
      setPickerInitialTab("document");
    }
  }, [pickerOpen]);
  const hasForkSource = useEvents((state) => Boolean(runId && state.byRun[runId]?.forkedFrom?.run_id));
  useEffect(() => {
    if (!runId) return;
    const onOpenSourceFiles = (ev: Event) => {
      const detail = (ev as CustomEvent<{ runId?: string }>).detail;
      if (detail?.runId && detail.runId !== runId) return;
      setMention(null);
      setReferenceSite(undefined);
      setPickerInitialTab("run_file");
      setPickerOpen(true);
    };
    window.addEventListener("jh:open-source-files-picker", onOpenSourceFiles);
    return () => window.removeEventListener("jh:open-source-files-picker", onOpenSourceFiles);
  }, [runId]);
  const [pickerPos, setPickerPos] = useState<{ left: number; bottom: number; width: number } | null>(null);
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null);
  const composerKey = runId || draftKey;
  const text = useDrafts((s) => s.composerText[composerKey] ?? "");
  const picks = useAttachments((state) => state.byComposer[composerKey] ?? EMPTY_PICKS);
  const clearPicks = useAttachments((state) => state.clear);
  const uploads = useChatUploads((state) => state.byComposer[composerKey] ?? EMPTY_UPLOADS);
  const clearUploads = useChatUploads((state) => state.clear);
  const uploadingCount = uploads.filter((item) => item.status === "uploading").length;
  const readyUploads = uploads.filter((item) => item.status === "ready" && item.attachment?.id);
  const status = useEvents((state) => state.byRun[runId]?.status ?? "idle");
  const resuming = useEvents((state) => Boolean(state.byRun[runId]?.resuming));
  const pendingSteers = useEvents((state) => state.byRun[runId]?.pendingSteers ?? EMPTY_STEERS);
  const busyMode = useMessageQueue((state) => state.busyMode);
  const setBusyMode = useMessageQueue((state) => state.setBusyMode);
  const queuedMessages = useMessageQueue((state) => (runId ? state.byRun[runId] ?? EMPTY_QUEUE : EMPTY_QUEUE));
  const queueDispatching = useMessageQueue((state) => Boolean(runId && state.dispatching[runId]));
  const quoteRequest = useUi((state) => state.evidenceQuoteRequest);
  const handledQuoteSeq = useRef(0);
  // A pending citation gate owns the run: the composer must not resume it with free text.
  const pendingReference = useEvents((state) => Boolean(lastReference(state.byRun[runId]?.turns)));
  const loadRuns = useRuns((s) => s.load);
  const running = status === "running";
  const taskOpt = useTaskOptions((state) => state.byKey[composerKey]);
  const selectedSkills = useMemo(() => getNormalizedSkills(taskOpt), [taskOpt]);
  const hasUnresolvedSkillName = selectedSkills.some((item) => !item.name);
  const skillPickerAvailable = !running && status !== "waiting_for_human" && !pendingReference && !sending && !pickerOpen;
  const canRemoveSkillChip = !running && status !== "waiting_for_human" && !sending;
  const [skillMention, setSkillMention] = useState<SkillMentionState | null>(null);
  const skillPickerBridgeRef = useRef<SkillPickerBridge | null>(null);
  const skillPickerOpen =
    skillPickerAvailable &&
    skillMention !== null &&
    text.slice(skillMention.start, skillMention.end) === `$${skillMention.query}`;
  const shouldMountSkillPicker = skillPickerOpen || hasUnresolvedSkillName;

  useEffect(() => {
    setSkillMention(null);
  }, [composerKey, skillPickerAvailable]);

  useEffect(() => {
    if (!skillPickerOpen && skillMention !== null) {
      setSkillMention(null);
    }
  }, [skillPickerOpen, skillMention]);

  const handleReplaceSkillText = useCallback(
    (nextText: string, caret: number) => {
      setText(nextText);
      requestAnimationFrame(() => {
        const el = ref.current;
        if (!el) return;
        el.focus();
        el.setSelectionRange(caret, caret);
      });
    },
    [setText],
  );

  const closeSkillPicker = useCallback(() => {
    setSkillMention(null);
    skillPickerBridgeRef.current?.close();
  }, []);

  const removeSelectedSkill = useCallback(
    (skillId: string) => {
      const store = useTaskOptions.getState();
      const prev = store.byKey[composerKey];
      const nextList = getNormalizedSkills(prev).filter((s) => s.id !== skillId);
      store.put(composerKey, withNormalizedSkills(prev, nextList));
    },
    [composerKey],
  );

  const selectSkillDirect = useCallback(
    (skill: Pick<Skill, "id" | "name" | "version">) => {
      const store = useTaskOptions.getState();
      const prev = store.byKey[composerKey];
      const current = getNormalizedSkills(prev);
      const existingIdx = current.findIndex((s) => s.id === skill.id);
      if (existingIdx >= 0) {
        const nextList = current.slice();
        nextList[existingIdx] = { id: skill.id, name: skill.name, version: skill.version };
        store.put(composerKey, withNormalizedSkills(prev, nextList));
      } else if (current.length >= MAX_SKILLS_PER_TURN) {
        toast(
          bilingual(`单轮最多组合 ${MAX_SKILLS_PER_TURN} 个技能`, `Up to ${MAX_SKILLS_PER_TURN} skills per turn`),
          true,
        );
      } else {
        store.put(
          composerKey,
          withNormalizedSkills(prev, [...current, { id: skill.id, name: skill.name, version: skill.version }]),
        );
      }
      closeSkillPicker();
    },
    [composerKey, closeSkillPicker],
  );
  const activeRun = useRuns((s) => s.runs.find((run) => run.id === runId));

  const selectedProvider = useSelectedProvider(providerId || activeRun?.provider_id);
  const effectiveProviderId = selectedProvider?.selection_id ?? selectedProvider?.id ?? activeRun?.provider_id ?? "";
  const effortOptions = selectedProvider?.reasoning_efforts ?? [];
  const effectiveEffort = resolveEffectiveEffort(selectedProvider, effortByProvider);

  function selectProvider(id: string) {
    setProviderId(id);
    setProviderOpen(false);
    setEffortOpen(false);
    useChatProviders.getState().select(id);
  }

  function applyEffort(raw: string) {
    if (!effectiveProviderId) return;
    const cleaned = raw.trim().toLowerCase();
    if (cleaned && !/^[a-z0-9][a-z0-9_-]{0,23}$/.test(cleaned)) {
      toast(tr("思考强度仅支持小写字母、数字、下划线或连字符，且需以字母或数字开头"), true);
      return;
    }
    useChatProviders.getState().setEffort(effectiveProviderId, cleaned);
    setEffortOpen(false);
    effortTriggerRef.current?.focus();
  }

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(170, Math.max(50, el.scrollHeight))}px`;
  }, [text]);

  useEffect(() => {
    if (!quoteRequest || quoteRequest.runId !== runId) return;
    if (handledQuoteSeq.current === quoteRequest.seq) return;
    const currentRequest = useUi.getState().evidenceQuoteRequest;
    if (!currentRequest || currentRequest.seq !== quoteRequest.seq || currentRequest.runId !== runId) return;
    handledQuoteSeq.current = quoteRequest.seq;
    useUi.getState().consumeEvidenceQuote(quoteRequest.seq);
    const current = ref.current?.value ?? text;
    const next = appendEvidenceMarker(current, quoteRequest.evidenceId);
    if (next === current) {
      toast(tr("该证据已在输入框中引用"));
    } else {
      setText(next);
      toast(tr("已引用到输入框"));
    }
    requestAnimationFrame(() => {
      const el = ref.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(next.length, next.length);
    });
  }, [quoteRequest, runId, text, setText]);

  const send = async (overridePrompt?: string, modeOverride?: "queue" | "steer") => {
    const prompt = (overridePrompt !== undefined ? overridePrompt : text).trim();
    const clearDraft = overridePrompt === undefined;
    if (clearDraft && skillPickerOpen) return;
    const readyAttachmentItems = clearDraft
      ? readyUploads.map((item) => item.attachment).filter((att): att is ChatAttachment => Boolean(att))
      : [];
    const attachmentIds = readyAttachmentItems.map((att) => att.id);
    if (clearDraft && uploadingCount > 0) {
      toast(tr("附件仍在上传中，请稍候"), true);
      return;
    }
    if ((!prompt && attachmentIds.length === 0) || sending || resuming || pendingReference || queueDispatching) return;
    if (running) {
      if (!runId) return;
      const refTargets = clearDraft ? picks.map((pick) => ({ id: pick.id, kind: pick.kind })) : [];
      const draftRefs = clearDraft ? [...picks] : [];
      const effectiveMode = modeOverride ?? busyMode;
      if (effectiveMode === "queue") {
        const added = useMessageQueue.getState().enqueue(runId, {
          prompt,
          providerId: effectiveProviderId,
          reasoningEffort: effectiveEffort,
          folderId,
          referenceTargets: refTargets,
          attachmentIds,
          references: draftRefs,
          attachments: readyAttachmentItems,
        });
        if (added) {
          if (clearDraft) {
            setText("");
            clearPicks(composerKey);
            clearUploads(composerKey);
          }
          const total = useMessageQueue.getState().byRun[runId]?.length ?? 1;
          toast(tr("已加入待发送队列（共 {0} 条）", total));
        }
        return;
      }
      setSending(true);
      try {
        const res = await post<{
          ok?: boolean;
          steer_id?: string;
          references?: ChatReference[];
          attachments?: Record<string, unknown>[];
        }>(
          `/api/agent/runs/${encodeURIComponent(runId)}/steer`,
          {
            content: prompt,
            reference_targets: refTargets,
            attachment_ids: attachmentIds,
          }
        );
        if (res?.steer_id) {
          const optRefs: ChatReference[] | undefined = res.references?.length
            ? res.references
            : draftRefs.length
              ? draftRefs.map((p) => ({ id: p.id, kind: p.kind, label: p.label, site: p.detail }))
              : undefined;
          const optAtts: ChatAttachment[] | undefined = res.attachments?.length
            ? res.attachments.map((raw) => normalizeServerAttachment(raw))
            : readyAttachmentItems.length
              ? readyAttachmentItems
              : undefined;
          useEvents.getState().recordOptimisticSteer(runId, {
            steerId: String(res.steer_id),
            content: prompt || tr("请查看我补充上传的附件。"),
            references: optRefs,
            attachments: optAtts,
          });
        }
        if (clearDraft) {
          setText("");
          clearPicks(composerKey);
          clearUploads(composerKey);
        }
        toast(tr("已插入纠偏指令，将在下一步生效"));
      } catch (err: any) {
        toast(err?.message ?? tr("插话发送失败"), true);
      } finally {
        setSending(false);
      }
      return;
    }
    if (runId) {
      useMessageQueue.getState().cancelPendingDispatch(runId);
    }
    const target = runId || generateRunId();
    setSending(true);
    try {
      if (status === "waiting_for_human") {
        if (attachmentIds.length > 0) {
          toast(tr("等待人工确认期间请先完成上方交互卡片，暂不支持直接随确认附带文件"), true);
          return;
        }
        if (await useEvents.getState().resume(target, prompt) && clearDraft) setText("");
        return;
      }
      const options = useTaskOptions.getState().byKey[composerKey];
      const { max_steps, max_tokens, max_cost_usd, task_options } = serializeTaskOptionsPayload(options);
      const res = await post<{ run_id: string; task_policy?: Pick<TaskOptions, "policy" | "permissions"> }>("/api/agent/start", {
        max_steps, max_tokens, max_cost_usd, task_options,
        prompt,
        run_id: target,
        folder_id: folderId,
        provider_id: effectiveProviderId,
        reasoning_effort: effectiveEffort,
        reference_targets: clearDraft ? picks.map((pick) => ({ id: pick.id, kind: pick.kind })) : [],
        attachment_ids: attachmentIds,
      });
      if (clearDraft) {
        setText("");
        clearPicks(composerKey);
        clearUploads(composerKey);
      }
      if (res?.run_id && (res.task_policy || options)) {
        useTaskOptions.getState().put(res.run_id, { policy: options?.policy, permissions: options?.permissions, ...res.task_policy, inherited: true });
        if (res.run_id !== composerKey) useTaskOptions.getState().put(composerKey);
      }
      if (res?.run_id && res.run_id !== runId) onStart(res.run_id);
      void loadRuns({ force: true });
    } catch (err: any) {
      toast(err?.message ?? tr("发送失败"), true);
    } finally {
      setSending(false);
    }
  };

  const handleFilesSelected = (fileList: FileList | File[] | null | undefined) => {
    if (!fileList) return;
    const files = Array.from(fileList).filter(Boolean);
    if (!files.length) return;
    void useChatUploads.getState().uploadFiles(composerKey, files);
  };

  const cancelSteer = async (steer: Turn, restoreToInput: boolean) => {
    const sid = steer.steerId;
    if (!runId || !sid || cancellingSteerId) return;
    setCancellingSteerId(sid);
    try {
      const res = await del<{
        ok?: boolean;
        content?: string;
        references?: Array<{ id?: string; kind?: string; label?: string; site?: string }>;
        attachments?: Record<string, unknown>[];
      }>(
        `/api/agent/runs/${encodeURIComponent(runId)}/steer/${encodeURIComponent(sid)}`
      );
      useEvents.getState().apply(runId, {
        kind: "steer_dropped",
        steer_ids: [sid],
        reason: "user_cancelled",
        ts: Date.now() / 1000,
      });
      if (restoreToInput) {
        const restored = (res?.content || steer.text || "").trim();
        const liveText = ref.current?.value ?? text;
        if (restored) {
          setText(liveText.trim() ? `${restored}\n${liveText}` : restored);
        }
        const restoredRefs: AttachmentRef[] = [];
        const rawRefs = Array.isArray(res?.references) && res.references.length ? res.references : steer.references ?? [];
        for (const r of rawRefs) {
          const rid = String(r?.id ?? "").trim();
          const kind =
            r?.kind === "vault" || r?.kind === "document" || r?.kind === "source" || r?.kind === "mail" || r?.kind === "mail_tag" || r?.kind === "run_file"
              ? r.kind
              : null;
          if (rid && kind) {
            restoredRefs.push({
              id: rid,
              kind,
              label: String(r.label || rid),
              detail: String(r.site || rid),
            });
          }
        }
        for (const item of restoredRefs) {
          useAttachments.getState().add(composerKey, item);
        }
        const restoredAtts: ChatAttachment[] = Array.isArray(res?.attachments) && res.attachments.length
          ? res.attachments.map((raw) => normalizeServerAttachment(raw))
          : steer.attachments ?? [];
        if (restoredAtts.length) {
          useChatUploads.getState().restoreReady(composerKey, restoredAtts);
        }
        requestAnimationFrame(() => ref.current?.focus());
        toast(tr("已撤回插话并放回输入框"));
      } else {
        toast(tr("已撤回插话"));
      }
    } catch (err: any) {
      toast(err?.message ?? tr("撤回插话失败"), true);
    } finally {
      setCancellingSteerId("");
    }
  };

  const stop = async () => {
    if (!runId) return;
    try {
      const res = await post<{
        status?: string;
        stop_code?: string;
        reason?: string;
        persisted?: boolean;
        persist_warning?: string;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/stop`);
      if (res?.status === "stopped") {
        const evStore = useEvents.getState();
        if (evStore.byRun[runId]?.status !== "stopped") {
          evStore.apply(runId, {
            kind: "status_change",
            status: "stopped",
            stop_code: res.stop_code || "user_stopped",
            reason: res.reason || tr("已由操作员手动停止任务。"),
            hint: tr("可输入「继续」从当前进度恢复执行。"),
            ts: Date.now() / 1000,
          });
        }
      }
      if (res?.persisted === false && res?.persist_warning) {
        toast(res.persist_warning, true);
      } else {
        toast(tr("已请求停止"));
      }
    } catch (err: any) {
      toast(err?.message ?? tr("停止失败"), true);
    }
  };

  const addPick = (pick: AttachmentRef) => {
    useAttachments.getState().add(composerKey, pick);
    if (mention) {
      const cleaned = `${text.slice(0, mention.start)}${text.slice(mention.start + 1 + mention.query.length)}`;
      setText(cleaned.replace(/[ \t]+$/, ""));
      const caret = mention.start;
      setMention(null);
      requestAnimationFrame(() => {
        const el = ref.current;
        if (!el) return;
        el.focus();
        el.setSelectionRange(caret, caret);
      });
    }
    setPickerOpen(false);
  };

  // `@` opens the picker only at line start or after whitespace/CJK punctuation, so an
  // email like `abc@host.com` never triggers it. IME composition is left untouched.
  const detectMention = (value: string, caret: number) => {
    const at = value.lastIndexOf("@");
    const tail = caret - at - 1;
    if (at < 0 || tail < 0 || tail > 40) {
      setMention(null);
      setPickerOpen(false);
      return;
    }
    const before = value.slice(0, caret);
    const match = /(^|[\s，。；、])@([^\s@]*)$/.exec(before);
    if (!match) {
      setMention(null);
      return;
    }
    setMention({ start: caret - match[2].length - 1, query: match[2] });
    setPickerOpen(true);
  };

  const updatePopoverPositions = useCallback(() => {
    const vw = window.visualViewport?.width ?? window.innerWidth;
    const vh = window.innerHeight;
    const margin = 8;
    if (pickerOpen && composerBoxRef.current) {
      const rect = composerBoxRef.current.getBoundingClientRect();
      const width = Math.min(360, vw - margin * 2);
      const left = Math.max(margin, Math.min(rect.left, vw - width - margin));
      setPickerPos({ left, bottom: Math.max(margin, vh - rect.top + 8), width });
    }
  }, [pickerOpen]);

  useLayoutEffect(() => {
    if (!pickerOpen) setPickerPos(null);
    if (pickerOpen) updatePopoverPositions();
    if (providerOpen) {
      const idx = modelOptions.findIndex((opt) => opt.selectionId === effectiveProviderId);
      setProviderHighlightIdx(idx >= 0 ? idx : modelOptions.length > 0 ? 0 : -1);
    }
    if (effortOpen) {
      setEffortDraft(effectiveEffort);
    }
  }, [pickerOpen, providerOpen, effortOpen, updatePopoverPositions, modelOptions, effectiveProviderId, effectiveEffort]);

  // Keep @ reference picker positioned and support keyboard navigation in provider listbox.
  useEffect(() => {
    if (!pickerOpen && !providerOpen) return;
    const onResizeOrScroll = (event?: Event) => {
      if (!pickerOpen) return;
      if (event?.target instanceof Node && pickerPanelRef.current?.contains(event.target)) {
        return;
      }
      updatePopoverPositions();
    };
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (
        pickerOpen &&
        !pickerPanelRef.current?.contains(target) &&
        !pickerTriggerRef.current?.contains(target)
      ) {
        setPickerOpen(false);
        setMention(null);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape" && pickerOpen) {
        event.preventDefault();
        event.stopPropagation();
        setPickerOpen(false);
        setMention(null);
        requestAnimationFrame(() => ref.current?.focus());
        return;
      }
      if (providerOpen && modelOptions.length > 0) {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          setProviderHighlightIdx((idx) => (idx + 1 + modelOptions.length) % modelOptions.length);
        } else if (event.key === "ArrowUp") {
          event.preventDefault();
          setProviderHighlightIdx((idx) => (idx - 1 + modelOptions.length) % modelOptions.length);
        } else if (event.key === "Enter" && providerHighlightIdx >= 0 && modelOptions[providerHighlightIdx]) {
          event.preventDefault();
          selectProvider(modelOptions[providerHighlightIdx].selectionId);
          providerTriggerRef.current?.focus();
        }
      }
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("resize", onResizeOrScroll);
    window.addEventListener("scroll", onResizeOrScroll, true);
    window.visualViewport?.addEventListener("resize", onResizeOrScroll);
    window.visualViewport?.addEventListener("scroll", onResizeOrScroll);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("resize", onResizeOrScroll);
      window.removeEventListener("scroll", onResizeOrScroll, true);
      window.visualViewport?.removeEventListener("resize", onResizeOrScroll);
      window.visualViewport?.removeEventListener("scroll", onResizeOrScroll);
    };
  }, [pickerOpen, providerOpen, modelOptions, providerHighlightIdx, updatePopoverPositions]);

  return (
    <div className="@container relative z-20 flex-none px-2.5 pb-2.5 pt-1.5 @[520px]:px-5 @[520px]:pb-3.5">
      <div className="mx-auto w-full max-w-[780px]">
        {pendingSteers.length > 0 && (
          <div className="mb-1.5 flex flex-col gap-1" data-pending-steers>
            {pendingSteers.map((steer) => {
              const sid = steer.steerId || "";
              const anyCancelling = Boolean(cancellingSteerId);
              return (
                <div
                  key={steer.id}
                  className="flex items-center gap-1.5 rounded-[10px] border border-amber/35 bg-amber/10 px-2.5 py-1.5 text-[11.5px] text-tx"
                >
                  <span className="shrink-0 rounded-full bg-amber/18 px-2 py-px text-[10px] font-semibold text-amber">
                    {tr("待注入插话")}
                  </span>
                  <span className="min-w-0 flex-1 truncate" title={steer.text}>
                    {steer.text}
                  </span>
                  <span className="hidden shrink-0 text-[10px] text-amber/85 @[480px]:inline">
                    {tr("将在下一步生效")}
                  </span>
                  {sid && (
                    <div className="flex shrink-0 items-center gap-0.5">
                      <button
                        type="button"
                        disabled={anyCancelling}
                        title={tr("撤回并放回输入框编辑")}
                        aria-label={tr("撤回并放回输入框编辑")}
                        onClick={() => void cancelSteer(steer, true)}
                        className="grid h-5 w-5 place-items-center rounded text-amber/85 hover:bg-amber/18 hover:text-tx disabled:opacity-45"
                      >
                        <Pencil size={10} strokeWidth={1.8} />
                      </button>
                      <button
                        type="button"
                        disabled={anyCancelling}
                        title={tr("取消此条插话")}
                        aria-label={tr("取消此条插话")}
                        onClick={() => void cancelSteer(steer, false)}
                        className="inline-flex h-5 items-center gap-0.5 rounded px-1.5 text-[10px] font-medium text-amber hover:bg-danger/15 hover:text-danger disabled:opacity-45"
                      >
                        <X size={11} strokeWidth={1.9} />
                        <span>{tr("撤回")}</span>
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
        {queuedMessages.length > 0 && (
          <div className="mb-1.5 rounded-[10px] border border-accent/30 bg-accent/6 px-2.5 py-1.5" data-message-queue>
            <div className="mb-1 flex items-center gap-1.5 text-[10px]">
              <ListOrdered size={11} strokeWidth={1.8} className="shrink-0 text-accent" />
              <span className="font-medium text-tx">
                {tr("待发送队列 · {0} 条", queuedMessages.length)}
              </span>
              <span className="min-w-0 flex-1 truncate text-tx3">
                {running ? tr("当前任务完成后自动按序发送") : tr("队列已暂停，可手动发送或清空")}
              </span>
              {!running && status !== "waiting_for_human" && !pendingReference && (
                <button
                  type="button"
                  disabled={queueDispatching}
                  onClick={() => void useMessageQueue.getState().dispatchNext(runId)}
                  className="inline-flex h-5 shrink-0 items-center gap-1 rounded border border-accent/35 bg-accent/12 px-1.5 text-[10px] font-medium text-accent hover:bg-accent/20 disabled:opacity-45"
                >
                  <Play size={9} strokeWidth={2} />
                  {tr("发下一条")}
                </button>
              )}
              <button
                type="button"
                onClick={() => useMessageQueue.getState().clear(runId)}
                className="shrink-0 rounded px-1 py-0.5 text-[10px] text-tx3 hover:text-danger"
              >
                {tr("清空")}
              </button>
            </div>
            <div className="flex flex-col gap-1">
              {queuedMessages.map((item, idx) => (
                <div
                  key={item.id}
                  className="flex items-center gap-1.5 rounded-md border border-line/80 bg-panel/85 px-2 py-1 text-[11px] text-tx"
                >
                  <span className="shrink-0 font-mono text-[9.5px] text-tx3">#{idx + 1}</span>
                  <span className="min-w-0 flex-1 truncate" title={item.prompt}>
                    {item.prompt || tr("（含附件）")}
                  </span>
                  {item.referenceTargets.length > 0 && (
                    <span className="shrink-0 rounded bg-panel2 px-1 py-px font-mono text-[9px] text-tx3" title={tr("引用")}>
                      @{item.referenceTargets.length}
                    </span>
                  )}
                  {item.attachmentIds.length > 0 && (
                    <span className="shrink-0 rounded bg-panel2 px-1 py-px font-mono text-[9px] text-tx3">
                      +{item.attachmentIds.length}
                    </span>
                  )}
                  {running && (
                    <button
                      type="button"
                      title={tr("改为运行中立即插话")}
                      aria-label={tr("改为运行中立即插话")}
                      onClick={() => void useMessageQueue.getState().promoteToSteer(runId, item.id)}
                      className="inline-flex h-5 shrink-0 items-center gap-0.5 rounded px-1 text-[9.5px] text-amber hover:bg-amber/15"
                    >
                      <CornerDownRight size={10} strokeWidth={1.8} />
                      <span>{tr("改插话")}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    title={tr("放回输入框编辑")}
                    aria-label={tr("放回输入框编辑")}
                    onClick={() => {
                      const removed = useMessageQueue.getState().remove(runId, item.id, { discardUploads: false });
                      if (removed) {
                        const liveText = ref.current?.value ?? text;
                        if (removed.prompt) {
                          setText(liveText.trim() ? `${removed.prompt}\n${liveText}` : removed.prompt);
                        }
                        if (removed.references?.length) {
                          for (const r of removed.references) {
                            useAttachments.getState().add(composerKey, r);
                          }
                        } else if (removed.referenceTargets.length) {
                          for (const t of removed.referenceTargets) {
                            useAttachments.getState().add(composerKey, {
                              id: t.id,
                              kind: t.kind,
                              label: t.id,
                              detail: t.id,
                            });
                          }
                        }
                        if (removed.attachments?.length) {
                          useChatUploads.getState().restoreReady(composerKey, removed.attachments);
                        }
                        requestAnimationFrame(() => ref.current?.focus());
                      }
                    }}
                    className="grid h-5 w-5 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
                  >
                    <Pencil size={10} strokeWidth={1.8} />
                  </button>
                  <button
                    type="button"
                    title={tr("移除队列项")}
                    aria-label={tr("移除队列项")}
                    onClick={() => useMessageQueue.getState().remove(runId, item.id, { discardUploads: true })}
                    className="grid h-5 w-5 shrink-0 place-items-center rounded text-tx3 hover:bg-danger/12 hover:text-danger"
                  >
                    <X size={11} strokeWidth={1.9} />
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}
        {runId && status !== "running" && status !== "waiting_for_human" && status !== "idle" && (
          <ComposerFollowUps
            runId={runId}
            disabled={sending || resuming || pendingReference}
            onSendPrompt={(prompt) => void send(prompt)}
          />
        )}
        <div
          ref={composerBoxRef}
          className={`relative w-full rounded-[14px] border bg-[var(--jh-elevated)] shadow-[var(--jh-sheen)] transition-colors duration-150 focus-within:border-[var(--jh-brand-line)] ${
            dragActive ? "border-[var(--jh-brand)] ring-2 ring-[var(--jh-brand-soft)]" : "border-[var(--jh-line-strong)]"
          }`}
          onDragOver={(e) => {
            if (Array.from(e.dataTransfer.types).includes("Files")) {
              e.preventDefault();
              setDragActive(true);
            }
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
              setDragActive(false);
            }
          }}
          onDrop={(e) => {
            if (!e.dataTransfer.files?.length) return;
            e.preventDefault();
            setDragActive(false);
            handleFilesSelected(e.dataTransfer.files);
          }}
        >
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => {
            handleFilesSelected(e.target.files);
            e.target.value = "";
          }}
        />
        {dragActive && (
          <div className="pointer-events-none absolute inset-0 z-30 grid place-items-center rounded-[14px] bg-accent/10 backdrop-blur-[1px]">
            <span className="rounded-lg border border-accent/45 bg-[var(--jh-popover)]/95 px-3 py-1.5 text-[11.5px] font-medium text-accent shadow-sm">
              {tr("松开以上传图片或文件")}
            </span>
          </div>
        )}
        {pickerOpen && pickerPos && typeof document !== "undefined" && createPortal(
          <div
            ref={pickerPanelRef}
            style={{ left: pickerPos.left, bottom: pickerPos.bottom, width: pickerPos.width }}
            className="fixed z-[85]"
          >
            <Suspense
              fallback={
                <div className="flex h-[120px] items-center justify-center rounded-xl border border-line-strong bg-[var(--jh-popover)] text-[11px] text-tx3 shadow-[var(--shadow-overlay)]">
                  <Loader2 size={14} className="mr-1.5 animate-spin text-accent" />
                  {tr("加载中…")}
                </div>
              }
            >
              <LazyReferencePicker
                onPick={addPick}
                allowSkill={!running && status !== "waiting_for_human"}
                allowSourceFiles={hasForkSource}
                runId={runId}
                onPickSkill={(skill) => {
                  selectSkillDirect(skill);
                  if (mention) {
                    const cleaned = `${text.slice(0, mention.start)}${text.slice(mention.start + 1 + mention.query.length)}`;
                    setText(cleaned.replace(/[ \t]+$/, ""));
                    const caret = mention.start;
                    setMention(null);
                    requestAnimationFrame(() => {
                      const el = ref.current;
                      if (!el) return;
                      el.focus();
                      el.setSelectionRange(caret, caret);
                    });
                  }
                  setPickerOpen(false);
                }}
                site={referenceSite?.site}
                initialTab={referenceSite?.vault ? "vault" : pickerInitialTab}
                initialQuery={mention?.query ?? ""}
                onClose={() => {
                  setPickerOpen(false);
                  setMention(null);
                  requestAnimationFrame(() => ref.current?.focus());
                }}
              />
            </Suspense>
          </div>,
          document.body
        )}
        {(picks.length > 0 || uploads.length > 0 || selectedSkills.length > 0) && (
          <div className="flex flex-wrap items-center gap-1.5 px-2.5 pt-2">
            {selectedSkills.map((item) => {
              const displayName = item.name || item.id;
              const ver = Number(item.version ?? 0);
              return (
                <span
                  key={item.id}
                  data-skill-chip={item.id}
                  className="inline-flex h-[22px] max-w-[260px] items-center gap-1 rounded-md border border-teal/35 bg-teal/10 px-1.5 text-[10.5px] text-tx"
                  title={bilingual("已引用技能：", "Referenced skill: ") + `$${displayName}` + (ver > 0 ? ` · v${ver}` : "")}
                >
                  <Sparkles size={11} className="flex-none text-teal" strokeWidth={1.8} />
                  <span className="truncate font-mono font-medium text-teal">${displayName}</span>
                  {ver > 0 && <span className="flex-none font-mono text-[9.5px] text-tx3">v{ver}</span>}
                  {canRemoveSkillChip && (
                    <button
                      type="button"
                      aria-label={bilingual("移除技能 ", "Remove skill ") + displayName}
                      className="grid place-items-center rounded text-tx3 hover:text-tx"
                      onClick={() => removeSelectedSkill(item.id)}
                    >
                      <X size={11} strokeWidth={1.9} />
                    </button>
                  )}
                </span>
              );
            })}
            {picks.map((pick) => (
              <span
                key={`${pick.kind}:${pick.id}`}
                className="inline-flex h-[22px] max-w-[240px] items-center gap-1 rounded-md border border-line bg-elev px-1.5 text-[10.5px] text-tx2"
                title={`${pick.label} · ${pick.detail}`}
              >
                {pick.kind === "vault" ? (
                  <KeyRound size={11} className="flex-none text-amber" strokeWidth={1.7} />
                ) : pick.kind === "source" ? (
                  <Code2 size={11} className="flex-none text-teal" strokeWidth={1.8} />
                ) : pick.kind === "mail" ? (
                  <Mail size={11} className="flex-none text-accent" strokeWidth={1.7} />
                ) : pick.kind === "mail_tag" ? (
                  <Tag size={11} className="flex-none text-amber" strokeWidth={1.7} />
                ) : pick.kind === "run_file" ? (
                  <FolderGit2 size={11} className="flex-none text-teal" strokeWidth={1.8} />
                ) : (
                  <FileText size={11} className="flex-none text-accent" strokeWidth={1.7} />
                )}
                <span className="truncate">{pick.label}</span>
                <button
                  type="button"
                  aria-label={tr("移除引用")}
                  className="grid place-items-center rounded text-tx3 hover:text-tx"
                  onClick={() => useAttachments.getState().remove(composerKey, pick.id)}
                >
                  <X size={11} strokeWidth={1.9} />
                </button>
              </span>
            ))}
            {uploads.map((item) => {
              const imgSrc = item.kind === "image" ? item.previewUrl || item.attachment?.url : "";
              return (
                <span
                  key={item.localId}
                  data-upload-chip={item.attachment?.id || item.localId}
                  className={`inline-flex max-w-[240px] items-center gap-1.5 rounded-lg border px-1.5 py-1 text-[10.5px] ${
                    item.status === "error"
                      ? "border-danger/45 bg-danger/10 text-danger"
                      : "border-line bg-elev text-tx2"
                  }`}
                  title={item.error || `${item.name} · ${fmtUploadSize(item.size)}`}
                >
                  {imgSrc ? (
                    <img
                      src={imgSrc}
                      alt={item.name}
                      className="h-7 w-7 flex-none rounded object-cover"
                    />
                  ) : (
                    <span className="grid h-6 w-6 flex-none place-items-center rounded bg-panel2 text-accent">
                      <FileText size={12} strokeWidth={1.7} />
                    </span>
                  )}
                  <span className="min-w-0">
                    <span className="block truncate font-medium text-tx">{item.name}</span>
                    <span className="block font-mono text-[9px] text-tx3">
                      {item.status === "uploading"
                        ? tr("上传中…")
                        : item.status === "error"
                          ? tr("上传失败")
                          : fmtUploadSize(item.size)}
                    </span>
                  </span>
                  {item.status === "uploading" && (
                    <Loader2 size={11} className="flex-none animate-spin text-accent" />
                  )}
                  <button
                    type="button"
                    aria-label={tr("移除附件")}
                    className="grid place-items-center rounded text-tx3 hover:text-tx"
                    onClick={() => useChatUploads.getState().remove(composerKey, item.localId)}
                  >
                    <X size={11} strokeWidth={1.9} />
                  </button>
                </span>
              );
            })}
          </div>
        )}
        {!running && status !== "waiting_for_human" && !picks.length && <SiteHint text={text} reference={(site, vault) => {
          setMention(null);
          setReferenceSite({ site, vault });
          setPickerOpen(true);
        }} />}
        {shouldMountSkillPicker && (
          <Suspense
            fallback={
              skillPickerOpen ? (
                <div
                  data-skill-dropdown
                  className="mx-2 mt-2 rounded-lg border border-line bg-panel p-2 text-xs text-tx3 shadow-sm"
                >
                  {bilingual("加载技能…", "Loading skills…")}
                </div>
              ) : null
            }
          >
            <LazySkillPicker
              composerKey={composerKey}
              text={text}
              available={skillPickerAvailable}
              canRemoveChip={canRemoveSkillChip}
              mention={skillMention}
              onReplaceText={handleReplaceSkillText}
              onClose={closeSkillPicker}
              bridgeRef={skillPickerBridgeRef}
            />
          </Suspense>
        )}
        <textarea
          ref={ref}
          data-composer
          data-composer-run={runId || ""}
          value={text}
          aria-label={tr("输入指令")}
          placeholder={
            pendingReference
              ? tr("请在上方授权卡片选择是否允许引用")
              : running
                ? busyMode === "queue"
                  ? tr("运行中：⏎ 排队等本轮完成，点「插话」下一步生效（Ctrl+⏎ 直接插话）…")
                  : tr("运行中：⏎ 下一步立即插话，点「排队」等本轮完成（Ctrl+⏎ 改为排队）…")
                : status === "waiting_for_human"
                  ? tr("也可在此补充说明以继续任务…")
                  : bilingual("输入指令，$ 选择技能，@ 引用，⌘K 打开命令面板…", "Type a request, $ for skills, @ for references, ⌘K for commands…")
          }
          rows={1}
          onChange={(e) => {
            setText(e.target.value);
            if (!composing.current && !(e.nativeEvent as InputEvent).isComposing) {
              const caret = e.target.selectionStart ?? e.target.value.length;
              setSkillMention(skillPickerAvailable ? detectSkillMention(e.target.value, caret) : null);
              detectMention(e.target.value, caret);
            }
          }}
          onCompositionStart={() => {
            closeSkillPicker();
            composing.current = true;
          }}
          onCompositionEnd={() => {
            composing.current = false;
          }}
          onPaste={(e) => {
            const dt = e.clipboardData;
            if (!dt) return;
            const pastedFiles: File[] = Array.from(dt.files ?? []);
            if (pastedFiles.length === 0 && dt.items) {
              for (const item of Array.from(dt.items)) {
                if (item.kind === "file") {
                  const f = item.getAsFile();
                  if (f) pastedFiles.push(f);
                }
              }
            }
            if (pastedFiles.length > 0) {
              e.preventDefault();
              handleFilesSelected(pastedFiles);
            }
          }}
          onKeyDown={(e) => {
            if (composing.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (skillPickerBridgeRef.current?.onKeyDown(e)) return;
            if (skillPickerOpen && ["ArrowUp", "ArrowDown", "Tab", "Enter", "Escape"].includes(e.key)) {
              if (e.key === "Tab") {
                closeSkillPicker();
              } else {
                e.preventDefault();
                e.stopPropagation();
                if (e.key === "Escape") closeSkillPicker();
                return;
              }
            }
            if (mention) {
              // The picker owns ↑/↓/Enter/Esc while an @ mention is open; never insert
              // a newline or send the prompt from here.
              if (["Enter", "ArrowUp", "ArrowDown", "Escape"].includes(e.key)) e.preventDefault();
              return;
            }
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              const altMode =
                running && (e.ctrlKey || e.metaKey || e.altKey)
                  ? busyMode === "queue"
                    ? "steer"
                    : "queue"
                  : undefined;
              void send(undefined, altMode);
            }
          }}
          className="max-h-[170px] min-h-[50px] w-full resize-none bg-transparent px-3 pb-0.5 pt-2.5 text-[13px] leading-relaxed text-tx outline-none"
        />
        <div className="flex flex-wrap items-center gap-1 @[460px]:gap-1.5 px-2 pb-1.5 pt-1">
          <div
            ref={providerWrapperRef}
            className={`relative min-w-0 flex-1 @[480px]:flex-initial ${
              running
                ? "max-w-[200px] @[640px]:max-w-[240px]"
                : "max-w-[260px] @[480px]:max-w-[280px]"
            }`}
          >
            <Popover
              open={providerOpen}
              onOpenChange={(open) => {
                if (open) setEffortOpen(false);
                setProviderOpen(open);
              }}
            >
              <PopoverTrigger asChild>
                <button
                  ref={providerTriggerRef}
                  type="button"
                  role="combobox"
                  aria-haspopup="listbox"
                  aria-expanded={providerOpen}
                  className="inline-flex h-[24px] max-sm:h-7 w-full max-w-[280px] items-center gap-1 whitespace-nowrap rounded-md border border-line bg-panel2 px-2 text-[10.5px] text-tx2 hover:border-accent/35 hover:text-tx"
                  title={selectedProvider ? `${selectedProvider.name} · ${selectedProvider.model}` : tr("切换模型供应商")}
                >
                  <Bot size={12} className="flex-none" strokeWidth={1.7} />
                  <span className="truncate">{selectedProvider ? selectedProvider.model : tr("配置模型")}</span>
                  <ChevronUp size={11} className={`flex-none transition-transform ${providerOpen ? "" : "rotate-180"}`} />
                </button>
              </PopoverTrigger>
              <PopoverContent
                ref={providerMenuRef}
                role="listbox"
                aria-label={tr("切换模型供应商")}
                side="top"
                align="start"
                sideOffset={8}
                className="z-[85] max-h-[340px] w-[min(340px,calc(100vw-16px))] overflow-auto overscroll-contain p-1.5"
              >
                {groupedModelOptions.map((group) => (
                  <div key={group.providerId} className="mb-1 last:mb-0">
                    {group.multiModel && (
                      <div className="flex items-center justify-between px-2 pb-0.5 pt-1 text-[9.5px] font-semibold uppercase tracking-wide text-tx3">
                        <span className="truncate">
                          {group.providerName}
                          {group.isDefault ? tr(" · 默认") : ""}
                        </span>
                        <span className="font-mono text-[9px] text-tx3/80">
                          {tr("{0} 个模型", group.items.length)}
                        </span>
                      </div>
                    )}
                    {group.items.map(({ option, flatIndex }) => {
                      const isSelected = option.selectionId === effectiveProviderId;
                      const isActive = flatIndex === providerHighlightIdx;
                      return (
                        <button
                          key={option.selectionId}
                          type="button"
                          role="option"
                          aria-selected={isSelected}
                          onMouseEnter={() => setProviderHighlightIdx(flatIndex)}
                          onClick={() => {
                            selectProvider(option.selectionId);
                            providerTriggerRef.current?.focus();
                          }}
                          className={`flex w-full items-center gap-2 rounded-md px-2 ${
                            group.multiModel ? "py-1.5" : "py-2"
                          } text-left transition-colors ${
                            isSelected
                              ? "bg-accent/14"
                              : isActive
                                ? "bg-accent/9"
                                : "hover:bg-accent/8"
                          }`}
                        >
                          <span className="min-w-0 flex-1">
                            {group.multiModel ? (
                              <span className="flex items-center gap-1.5">
                                <span className="truncate font-mono text-[10.5px] font-medium text-tx">
                                  {option.label !== option.model ? option.label : option.model}
                                </span>
                                {option.isPrimaryModel && (
                                  <span className="shrink-0 rounded bg-accent/15 px-1 py-px text-[8.5px] text-accent">
                                    {tr("主")}
                                  </span>
                                )}
                              </span>
                            ) : (
                              <>
                                <span className="block truncate text-[11px] font-medium text-tx">
                                  {option.providerName}
                                  {option.isDefaultProvider ? tr(" · 默认") : ""}
                                </span>
                                <span className="block truncate font-mono text-[9.5px] text-tx3">
                                  {option.model}
                                </span>
                              </>
                            )}
                            {group.multiModel && option.label !== option.model && (
                              <span className="block truncate font-mono text-[9px] text-tx3">
                                {option.model}
                              </span>
                            )}
                          </span>
                          {isSelected && <Check size={13} className="flex-none text-accent" />}
                        </button>
                      );
                    })}
                  </div>
                ))}
                {!modelOptions.length && (
                  <div className="flex flex-col items-start gap-1.5 px-2 py-2.5">
                    <p className="text-[10.5px] text-tx3">{tr("请先在系统设置中配置模型供应商。")}</p>
                    <button
                      type="button"
                      onClick={() => {
                        setProviderOpen(false);
                        useUi.getState().setSettingsTab("providers");
                        useUi.getState().setView("settings");
                      }}
                      className="rounded-md bg-accent px-2.5 py-1 text-[10.5px] font-medium text-[color:var(--accent-fg)] hover:brightness-105"
                    >
                      {tr("前往配置模型")}
                    </button>
                  </div>
                )}
              </PopoverContent>
            </Popover>
          </div>
          {selectedProvider && (
            <div ref={effortWrapperRef} className="relative shrink-0">
              <Popover
                open={effortOpen}
                onOpenChange={(open) => {
                  if (open) setProviderOpen(false);
                  setEffortOpen(open);
                }}
              >
                <PopoverTrigger asChild>
                  <button
                    ref={effortTriggerRef}
                    type="button"
                    role="combobox"
                    aria-haspopup="listbox"
                    aria-expanded={effortOpen}
                    aria-label={tr("切换思考强度")}
                    title={effectiveEffort ? tr("思考强度：{0}", effectiveEffort) : tr("思考强度：默认（不携带参数）")}
                    className={`inline-flex h-[24px] max-sm:h-7 items-center gap-1 rounded-md border px-2 text-[10.5px] transition-colors ${
                      effectiveEffort
                        ? "border-accent/45 bg-accent/10 font-medium text-accent hover:bg-accent/16"
                        : "border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx"
                    }`}
                  >
                    <Brain size={12} className="flex-none" strokeWidth={1.7} />
                    <span className="hidden @[440px]:inline text-tx3">{tr("思考")}</span>
                    <span className="max-w-[72px] truncate font-mono">{effectiveEffort || tr("默认")}</span>
                    <ChevronUp size={11} className={`flex-none transition-transform ${effortOpen ? "" : "rotate-180"}`} />
                  </button>
                </PopoverTrigger>
                <PopoverContent
                  ref={effortMenuRef}
                  role="listbox"
                  aria-label={tr("切换思考强度")}
                  side="top"
                  align="start"
                  sideOffset={8}
                  className="z-[85] max-h-[280px] w-[min(256px,calc(100vw-16px))] overflow-auto overscroll-contain p-1.5"
                >
                  <div className="mb-1 px-2 pt-0.5">
                    <div className="text-[10.5px] font-medium text-tx">{tr("思考强度")}</div>
                    <div className="text-[9.5px] text-tx3">
                      {effortOptions.length > 0
                        ? tr("由当前模型供应商返回，按次生效")
                        : tr("当前模型未返回预设档位，可留空或手填")}
                    </div>
                  </div>
                  <button
                    type="button"
                    role="option"
                    aria-selected={!effectiveEffort}
                    onClick={() => applyEffort("")}
                    className={`flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[11px] transition-colors ${
                      !effectiveEffort ? "bg-accent/14 font-medium text-tx" : "text-tx2 hover:bg-accent/8 hover:text-tx"
                    }`}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block">{tr("默认")}</span>
                      <span className="block text-[9.5px] text-tx3">{tr("不携带思考强度参数")}</span>
                    </span>
                    {!effectiveEffort && <Check size={13} className="flex-none text-accent" />}
                  </button>
                  {effortOptions.length > 0 ? (
                    effortOptions.map((opt) => {
                      const isSelected = effectiveEffort === opt;
                      return (
                        <button
                          key={opt}
                          type="button"
                          role="option"
                          aria-selected={isSelected}
                          onClick={() => applyEffort(opt)}
                          className={`mt-0.5 flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left font-mono text-[11px] transition-colors ${
                            isSelected ? "bg-accent/14 font-medium text-accent" : "text-tx hover:bg-accent/8"
                          }`}
                        >
                          <span className="min-w-0 flex-1 truncate">{opt}</span>
                          {isSelected && <Check size={13} className="flex-none text-accent" />}
                        </button>
                      );
                    })
                  ) : (
                    <div className="mt-1.5 border-t border-line px-1 pt-1.5">
                      <div className="flex items-center gap-1">
                        <input
                          type="text"
                          value={effortDraft}
                          maxLength={24}
                          aria-label={tr("自定义思考强度")}
                          placeholder={tr("如 low / medium / high")}
                          autoComplete="off"
                          spellCheck={false}
                          onChange={(event) => {
                            const cleaned = event.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, "").slice(0, 24);
                            setEffortDraft(cleaned);
                          }}
                          onKeyDown={(event) => {
                            if (event.key === "Enter") {
                              event.preventDefault();
                              applyEffort(effortDraft);
                            }
                          }}
                          className="h-7 min-w-0 flex-1 rounded-md border border-line bg-panel2 px-2 font-mono text-[10.5px] text-tx outline-none placeholder:font-sans placeholder:text-tx3 focus:border-accent/55"
                        />
                        <button
                          type="button"
                          onClick={() => applyEffort(effortDraft)}
                          className="h-7 shrink-0 rounded-md bg-accent px-2 text-[10.5px] font-medium text-[color:var(--accent-fg)] hover:brightness-105"
                        >
                          {tr("应用")}
                        </button>
                      </div>
                      <p className="mt-1 text-[9.5px] leading-relaxed text-tx3">
                        {tr("在系统设置「模型配置」点击拉取模型可同步预设档位。")}
                      </p>
                    </div>
                  )}
                </PopoverContent>
              </Popover>
            </div>
          )}
          <div className="flex shrink-0 items-center gap-1">
            {!running && status !== "waiting_for_human" && <TaskControls composerKey={composerKey} runId={runId} disabled={sending} />}
            <button
              type="button"
              aria-label={tr("上传图片或文件")}
              title={tr("上传图片或文件（支持拖拽与粘贴截图）")}
              disabled={uploads.length >= 6}
              className="inline-flex h-[23px] items-center gap-1 whitespace-nowrap rounded-md border border-line bg-panel2 px-1.5 @[470px]:px-2 text-[10.5px] text-tx2 hover:border-accent/35 hover:text-tx disabled:opacity-50"
              onClick={() => fileInputRef.current?.click()}
            >
              <Plus size={12} strokeWidth={1.7} />
              <span className="hidden @[470px]:inline">{tr("上传")}</span>
            </button>
            <button
              ref={pickerTriggerRef}
              type="button"
              aria-expanded={pickerOpen}
              aria-label={tr("引用文档或密钥")}
              title={tr("引用文档或密钥")}
              className="inline-flex h-[23px] items-center gap-1 whitespace-nowrap rounded-md border border-line bg-panel2 px-1.5 @[470px]:px-2 text-[10.5px] text-tx2 hover:border-accent/35 hover:text-tx"
              onClick={() => setPickerOpen((open) => !open)}
            >
              <Paperclip size={12} strokeWidth={1.7} />
              <span className="hidden @[470px]:inline">{tr("引用")}</span>
            </button>
          </div>
          <div className="ml-auto flex shrink-0 items-center gap-1 @[460px]:gap-1.5">
            <TokenUsagePill runId={runId} />
            {pendingReference && (
              <span className="text-[10px] text-amber">{tr("请在上方授权卡片选择是否允许引用")}</span>
            )}
            {!running && (
              <span className="hidden @[560px]:inline select-none pr-1 font-mono text-[10px] text-tx3/65">
                {tr("⏎ 发送")}
              </span>
            )}
            {running ? (
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  aria-label={tr("排队发送")}
                  title={
                    busyMode === "queue"
                      ? tr("排队发送（⏎ 默认）：当前任务完成后自动按序发送；Ctrl+⏎ 可直接插话")
                      : tr("排队发送：当前任务完成后自动按序发送（点击后设为 ⏎ 默认）")
                  }
                  disabled={sending || uploadingCount > 0 || resuming || pendingReference || queueDispatching || (!text.trim() && readyUploads.length === 0)}
                  onClick={() => {
                    setBusyMode("queue");
                    void send(undefined, "queue");
                  }}
                  className={
                    busyMode === "queue"
                      ? "inline-flex h-[27px] items-center gap-1 whitespace-nowrap rounded-[7px] border border-accent/55 bg-accent/18 px-1.5 @[420px]:px-2 text-[10.5px] font-semibold text-accent transition-colors hover:bg-accent/26 disabled:opacity-40"
                      : "inline-flex h-[27px] items-center gap-1 whitespace-nowrap rounded-[7px] border border-line-strong bg-panel px-1.5 @[420px]:px-2 text-[10.5px] font-medium text-tx2 transition-colors hover:border-accent/40 hover:text-tx disabled:opacity-40"
                  }
                >
                  <ListOrdered size={12} strokeWidth={1.9} />
                  <span className="hidden @[420px]:inline">{tr("排队")}</span>
                  {busyMode === "queue" && (
                    <span className="hidden @[540px]:inline font-mono text-[9.5px] opacity-75">⏎</span>
                  )}
                </button>
                <button
                  type="button"
                  aria-label={tr("插话发送")}
                  title={
                    busyMode === "steer"
                      ? tr("插话纠偏（⏎ 默认）：不中断任务，下一步生效；Ctrl+⏎ 可改为排队")
                      : tr("插话纠偏：不中断任务，下一步生效（点击后设为 ⏎ 默认）")
                  }
                  disabled={sending || uploadingCount > 0 || resuming || pendingReference || queueDispatching || (!text.trim() && readyUploads.length === 0)}
                  onClick={() => {
                    setBusyMode("steer");
                    void send(undefined, "steer");
                  }}
                  className={
                    busyMode === "steer"
                      ? "inline-flex h-[27px] items-center gap-1 whitespace-nowrap rounded-[7px] border border-amber/60 bg-amber/20 px-1.5 @[420px]:px-2 text-[10.5px] font-semibold text-amber transition-colors hover:bg-amber/28 disabled:opacity-40"
                      : "inline-flex h-[27px] items-center gap-1 whitespace-nowrap rounded-[7px] border border-line-strong bg-panel px-1.5 @[420px]:px-2 text-[10.5px] font-medium text-tx2 transition-colors hover:border-amber/45 hover:text-amber disabled:opacity-40"
                  }
                >
                  <CornerDownRight size={12} strokeWidth={1.9} />
                  <span className="hidden @[420px]:inline">{tr("插话")}</span>
                  {busyMode === "steer" && (
                    <span className="hidden @[540px]:inline font-mono text-[9.5px] opacity-75">⏎</span>
                  )}
                </button>
                <button
                  type="button"
                  aria-label={tr("停止任务")}
                  title={tr("停止任务")}
                  onClick={() => void stop()}
                  className="grid h-[27px] w-[27px] place-items-center rounded-[7px] border border-danger/30 bg-danger/12 text-danger hover:bg-danger/20"
                >
                  <Square size={12} strokeWidth={1.8} />
                </button>
              </div>
            ) : (
              <button
                type="button"
                aria-label={tr("发送")}
                title={tr("发送")}
                disabled={skillPickerOpen || sending || uploadingCount > 0 || resuming || pendingReference || queueDispatching || (!text.trim() && readyUploads.length === 0)}
                onClick={() => void send()}
                className="grid h-7 w-7 shrink-0 place-items-center rounded-[8px] bg-[var(--jh-brand)] text-[color:var(--jh-brand-fg)] shadow-[0_2px_12px_var(--jh-brand-glow)] transition-all duration-150 hover:brightness-110 disabled:opacity-40"
              >
                <ArrowUp size={14} strokeWidth={1.9} />
              </button>
            )}
          </div>
        </div>
        </div>
      </div>
    </div>
  );
}

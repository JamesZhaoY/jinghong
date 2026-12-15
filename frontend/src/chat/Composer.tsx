import { tr } from "@/i18n";
import { useEffect, useRef, useState } from "react";
import { ArrowUp, Bot, Check, ChevronUp, FileText, KeyRound, Paperclip, Square, X } from "lucide-react";
import { post } from "@/lib/api";
import { useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";
import { useEvents, useRunSlice } from "@/stores/events";
import { useChatProviders, useSelectedProvider } from "@/stores/chatProviders";
import { useAttachments, type AttachmentRef } from "@/stores/attachments";
import { FollowUpChips } from "@/chat/FollowUpChips";
import { ReferencePicker } from "@/chat/ReferencePicker";
import type { ReferenceRef, Turn } from "@/lib/types";

// Stable empty array: zustand v5 compares selector output by reference, and a fresh
// `[]` per snapshot makes React 19 re-render forever (error #185).
const EMPTY_PICKS: AttachmentRef[] = [];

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

export function Composer({ runId, draftKey, folderId, text, setText, onStart }: {
  runId: string;
  draftKey: string;
  folderId: string;
  text: string;
  setText: (value: string) => void;
  onStart: (id: string) => void;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const composing = useRef(false);
  const [sending, setSending] = useState(false);
  const providers = useChatProviders((state) => state.providers);
  const [providerId, setProviderId] = useState("");
  const [providerOpen, setProviderOpen] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null);
  const composerKey = runId || draftKey;
  const picks = useAttachments((state) => state.byComposer[composerKey] ?? EMPTY_PICKS);
  const clearPicks = useAttachments((state) => state.clear);
  const runSlice = useRunSlice(runId);
  // A pending citation gate owns the run: the composer must not resume it with free text.
  const pendingReference = useEvents((state) => Boolean(lastReference(state.byRun[runId]?.turns)));
  const status = runSlice?.status ?? "idle";
  const pendingSteers = runSlice?.pendingSteers ?? [];
  const loadRuns = useRuns((s) => s.load);
  const running = status === "running";
  const activeRun = useRuns((s) => s.runs.find((run) => run.id === runId));

  const selectedProvider = useSelectedProvider(providerId || activeRun?.provider_id);
  const effectiveProviderId = selectedProvider?.id ?? activeRun?.provider_id ?? "";

  function selectProvider(id: string) {
    setProviderId(id);
    setProviderOpen(false);
    useChatProviders.getState().select(id);
  }

  useEffect(() => {
    if (!providerOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setProviderOpen(false);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [providerOpen]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(170, Math.max(50, el.scrollHeight))}px`;
  }, [text]);

  const send = async (overridePrompt?: string) => {
    const prompt = (overridePrompt !== undefined ? overridePrompt : text).trim();
    if (!prompt || sending || runSlice?.resuming || pendingReference) return;
    const clearDraft = overridePrompt === undefined;
    if (running) {
      if (!runId) return;
      setSending(true);
      try {
        await post(`/api/agent/runs/${encodeURIComponent(runId)}/steer`, {
          content: prompt,
          reference_targets: clearDraft ? picks.map((pick) => ({ id: pick.id, kind: pick.kind })) : [],
        });
        if (clearDraft) {
          setText("");
          clearPicks(composerKey);
        }
        toast(tr("已插入纠偏指令，将在下一步生效"));
      } catch (err: any) {
        toast(err?.message ?? tr("插话发送失败"), true);
      } finally {
        setSending(false);
      }
      return;
    }
    const target = runId || generateRunId();
    setSending(true);
    try {
      if (status === "waiting_for_human") {
        if (await useEvents.getState().resume(target, prompt) && clearDraft) setText("");
        return;
      }
      const res = await post<{ run_id: string; title?: string; folder_id?: string }>("/api/agent/start", {
        prompt,
        run_id: target,
        folder_id: folderId,
        provider_id: effectiveProviderId,
        reference_targets: clearDraft ? picks.map((pick) => ({ id: pick.id, kind: pick.kind })) : [],
      });
      if (clearDraft) {
        setText("");
        clearPicks(composerKey);
      }
      if (res?.run_id && res.run_id !== runId) onStart(res.run_id);
      void loadRuns();
    } catch (err: any) {
      toast(err?.message ?? tr("发送失败"), true);
    } finally {
      setSending(false);
    }
  };

  const stop = async () => {
    if (!runId) return;
    try {
      const res = await post<{ persisted?: boolean; persist_warning?: string }>(
        `/api/agent/runs/${encodeURIComponent(runId)}/stop`
      );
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

  return (
    <div className="flex-none px-5 pb-3.5 pt-1.5 max-[480px]:px-2.5 max-[480px]:pb-2">
      <div className="mx-auto w-full max-w-[780px]">
        {pendingSteers.length > 0 && (
          <div className="mb-1.5 flex flex-col gap-1" data-pending-steers>
            {pendingSteers.map((steer) => (
              <div
                key={steer.id}
                className="flex items-center gap-2 rounded-[10px] border border-amber/35 bg-amber/10 px-2.5 py-1.5 text-[11.5px] text-tx"
              >
                <span className="shrink-0 rounded-full bg-amber/18 px-2 py-px text-[10px] font-semibold text-amber">
                  {tr("待注入插话")}
                </span>
                <span className="min-w-0 flex-1 truncate">{steer.text}</span>
                <span className="shrink-0 text-[10px] text-amber/85">{tr("将在下一步生效")}</span>
              </div>
            ))}
          </div>
        )}
        <FollowUpChips
          runId={runId}
          status={status}
          hasBudgetPause={Boolean(runSlice?.lastBudgetMessage)}
          pendingProposals={runSlice?.pendingProposals ?? 0}
          turns={runSlice?.turns ?? []}
          totalToolCalls={runSlice?.toolCallsCount ?? 0}
          toolSummary={runSlice?.historyWindow?.toolSummary}
          browserPreviews={runSlice?.browserPreviews}
          disabled={sending || Boolean(runSlice?.resuming) || pendingReference}
          onSendPrompt={(prompt) => void send(prompt)}
        />
        <div className="relative w-full rounded-[14px] border border-line-strong bg-panel2 transition-colors duration-150 focus-within:border-accent/45">
        {pickerOpen && (
          <>
            <button
              type="button"
              aria-label={tr("关闭引用选择")}
              className="fixed inset-0 z-40 cursor-default"
              onClick={() => {
                setPickerOpen(false);
                setMention(null);
              }}
            />
            <div className="absolute bottom-[calc(100%+8px)] left-0 z-50 max-[640px]:inset-x-0">
              <ReferencePicker
                onPick={addPick}
                initialQuery={mention?.query ?? ""}
                onClose={() => {
                  setPickerOpen(false);
                  setMention(null);
                  requestAnimationFrame(() => ref.current?.focus());
                }}
              />
            </div>
          </>
        )}
        {picks.length > 0 && (
          <div className="flex flex-wrap gap-1.5 px-2.5 pt-2">
            {picks.map((pick) => (
              <span
                key={pick.id}
                className="inline-flex h-[22px] max-w-[240px] items-center gap-1 rounded-md border border-line bg-elev px-1.5 text-[10.5px] text-tx2"
                title={`${pick.label} · ${pick.detail}`}
              >
                {pick.kind === "vault" ? <KeyRound size={11} className="flex-none text-amber" strokeWidth={1.7} /> : <FileText size={11} className="flex-none text-accent" strokeWidth={1.7} />}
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
          </div>
        )}
        <textarea
          ref={ref}
          data-composer
          value={text}
          aria-label={tr("输入指令")}
          placeholder={
            pendingReference
              ? tr("请在上方授权卡片选择是否允许引用")
              : running
                ? tr("任务运行中，输入插话纠偏指令（将在下一步生效）…")
                : status === "waiting_for_human"
                  ? tr("填写验证码或说明，jinghong 会据此继续…")
                  : tr("输入指令，或按 ⌘K 打开命令面板…")
          }
          rows={1}
          onChange={(e) => {
            setText(e.target.value);
            if (!composing.current && !(e.nativeEvent as InputEvent).isComposing) {
              detectMention(e.target.value, e.target.selectionStart ?? e.target.value.length);
            }
          }}
          onCompositionStart={() => {
            composing.current = true;
          }}
          onCompositionEnd={() => {
            composing.current = false;
          }}
          onKeyDown={(e) => {
            if (composing.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (mention) {
              // The picker owns ↑/↓/Enter/Esc while an @ mention is open; never insert
              // a newline or send the prompt from here.
              if (["Enter", "ArrowUp", "ArrowDown", "Escape"].includes(e.key)) e.preventDefault();
              return;
            }
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void send();
            }
          }}
          className="max-h-[170px] min-h-[50px] w-full resize-none bg-transparent px-3 pb-0.5 pt-2.5 text-[13px] leading-relaxed text-tx outline-none"
        />
        <div className="flex flex-wrap items-center gap-1.5 px-2 pb-1.5 pt-1">
          <div className="relative min-w-0 max-w-[70%]">
            <button
              type="button"
              aria-expanded={providerOpen}
              className="inline-flex h-[23px] max-w-[min(280px,100%)] items-center gap-1 rounded-md border border-line bg-panel2 px-2 text-[10.5px] text-tx2 hover:border-accent/35 hover:text-tx"
              title={tr("切换模型供应商")}
              onClick={() => setProviderOpen((open) => !open)}
            >
              <Bot size={12} className="flex-none" strokeWidth={1.7} />
              <span className="truncate">{selectedProvider ? `${selectedProvider.name} · ${selectedProvider.model}` : tr("配置模型")}</span>
              <ChevronUp size={11} className={`flex-none transition-transform ${providerOpen ? "" : "rotate-180"}`} />
            </button>
            {providerOpen && (
              <>
                <button type="button" aria-label={tr("关闭模型列表")} className="fixed inset-0 z-40 cursor-default" onClick={() => setProviderOpen(false)} />
                <div className="absolute bottom-[calc(100%+8px)] left-0 z-50 max-h-64 w-[min(320px,80vw)] overflow-auto rounded-lg border border-line-strong bg-elev p-1.5 shadow-xl">
                  {providers.map((provider) => (
                    <button
                      key={provider.id}
                      type="button"
                      onClick={() => selectProvider(provider.id)}
                      className="flex w-full items-center gap-2 rounded-md px-2 py-2 text-left hover:bg-accent/8"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[11px] text-tx">{provider.name}{provider.is_default ? tr(" · 默认") : ""}</span>
                        <span className="block truncate font-mono text-[9.5px] text-tx3">{provider.model}</span>
                      </span>
                      {provider.id === effectiveProviderId && <Check size={13} className="flex-none text-accent" />}
                    </button>
                  ))}
                  {!providers.length && <p className="px-2 py-3 text-[10.5px] text-tx3">{tr("请先在系统设置中配置模型供应商。")}</p>}
                </div>
              </>
            )}
          </div>
          <div>
            <button
              type="button"
              aria-expanded={pickerOpen}
              aria-label={tr("引用文档或密钥")}
              title={tr("引用文档或密钥")}
              className="inline-flex h-[23px] items-center gap-1 rounded-md border border-line bg-panel2 px-2 text-[10.5px] text-tx2 hover:border-accent/35 hover:text-tx"
              onClick={() => setPickerOpen((open) => !open)}
            >
              <Paperclip size={12} strokeWidth={1.7} />
              <span className="hidden min-[520px]:inline">{tr("引用")}</span>
            </button>
          </div>
          <span className="flex-1" />
          {pendingReference && (
            <span className="text-[10px] text-amber">{tr("请在上方授权卡片选择是否允许引用")}</span>
          )}
          <span className="rounded border border-line-strong px-1.5 py-0.5 font-mono text-[10px] text-tx3">
            {running ? tr("⏎ 插话") : tr("⏎ 发送")}
          </span>
          {running ? (
            <div className="flex items-center gap-1">
              <button
                type="button"
                aria-label={tr("插话纠偏")}
                title={tr("发送运行中插话纠偏（不中断任务）")}
                disabled={sending || runSlice?.resuming || pendingReference || !text.trim()}
                onClick={() => void send()}
                className="inline-flex h-[27px] items-center gap-1 rounded-[7px] border border-amber/40 bg-amber/12 px-2 text-[10.5px] font-medium text-amber transition-colors hover:bg-amber/20 disabled:opacity-40"
              >
                <ArrowUp size={13} strokeWidth={1.9} />
                <span className="hidden min-[460px]:inline">{tr("插话")}</span>
              </button>
              <button
                type="button"
                aria-label={tr("停止任务")}
                title={tr("停止任务")}
                onClick={() => void stop()}
                className="grid h-[27px] w-[27px] place-items-center rounded-[7px] border border-danger/30 bg-danger/12 text-danger"
              >
                <Square size={12} strokeWidth={1.8} />
              </button>
            </div>
          ) : (
            <button
              type="button"
              aria-label={tr("发送")}
              title={tr("发送")}
              disabled={sending || runSlice?.resuming || pendingReference || !text.trim()}
              onClick={() => void send()}
              className="grid h-[27px] w-[27px] place-items-center rounded-[7px] bg-[linear-gradient(180deg,#8794f5,#6f7de9)] text-[#0b0c16] disabled:opacity-40"
            >
              <ArrowUp size={14} strokeWidth={1.9} />
            </button>
          )}
        </div>
        </div>
      </div>
    </div>
  );
}

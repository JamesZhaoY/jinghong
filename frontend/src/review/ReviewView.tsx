import { tr } from "@/i18n";
import { bilingual, getLocale, useLocaleKey } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  AlertTriangle,
  Check,
  CircleCheck,
  Code2,
  CreditCard,
  ExternalLink,
  Eye,
  EyeOff,
  FileText,
  GitCompareArrows,
  Maximize2,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { ApiError, get, listOf, patch, post } from "@/lib/api";
import type { BankCardSecret, Prompt } from "@/lib/types";
import { fmtRelative } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useEvents } from "@/stores/events";
import { useReviewUndoQueue, type ProposalReconcileDetail } from "@/stores/reviewUndoQueue";

export interface ReviewHotkeyGuardFlags {
  paletteOpen: boolean;
  askingSecret: boolean;
  batchApproveOpen: boolean;
  batchRejectOpen: boolean;
  previewModalOpen: boolean;
  busy: boolean;
  batchBusy: boolean;
  editing: boolean;
  hasOpenModalDialog: boolean;
}

export function shouldIgnoreReviewHotkey(
  ev: Pick<KeyboardEvent, "key" | "repeat" | "defaultPrevented" | "isComposing" | "metaKey" | "ctrlKey" | "altKey">,
  flags: ReviewHotkeyGuardFlags,
  activeEl?: { tagName?: string; isContentEditable?: boolean } | null,
): boolean {
  if (ev.defaultPrevented || ev.isComposing || ev.metaKey || ev.ctrlKey || ev.altKey) return true;
  if (
    flags.paletteOpen ||
    flags.askingSecret ||
    flags.batchApproveOpen ||
    flags.batchRejectOpen ||
    flags.previewModalOpen ||
    flags.busy ||
    flags.batchBusy ||
    flags.editing ||
    flags.hasOpenModalDialog
  ) {
    return true;
  }
  const tag = activeEl?.tagName?.toUpperCase() ?? "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || activeEl?.isContentEditable) {
    return true;
  }
  const key = ev.key.toLowerCase();
  // Never allow auto-repeat (holding A or R) to trigger consecutive approvals/rejections.
  if (ev.repeat && (key === "a" || key === "r")) return true;
  return false;
}
import { useUi } from "@/stores/ui";
import { Button, Checkbox, EmptyState, IconButton, Input, Pill, Segment, Select, Switch, Textarea } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/Dialog";
import { RevealCountdown, useSecretReveal } from "@/components/SecretReveal";
import { TextDiffView } from "@/components/TextDiffView";
import { DocMarkdown } from "@/docs/DocMarkdown";
import { cn } from "@/components/ui/cn";
import { useTopbarSlot } from "@/shell/topbarSlot";

interface ProposalBaseline {
  kind: "document" | "source_code";
  match_kind: "exact" | "same_site";
  id: string;
  site: string;
  title: string;
  summary?: string;
  body_md?: string;
  filename?: string;
  language?: string;
  description?: string;
  code?: string;
  version: number;
  updated_at: number;
}

interface ProposalRow {
  id: string;
  kind: string;
  title: string;
  site: string;
  summary: string;
  agent_label: string;
  run_id: string;
  status: string;
  content_hash: string;
  has_secret?: boolean;
  secret_masked?: string;
  created_at: number;
  payload: Record<string, any>;
}

const KIND_LABEL: Record<string, string> = {
  get credential() { return tr("凭据"); },
  get document() { return tr("文档"); },
  get source_code() { return tr("源码"); },
};
const IMMUTABLE_CRED_FIELDS = new Set(["kind", "card_masked", "card_expiry", "card_brand", "account_masked"]);
const IMMUTABLE_SOURCE_FIELDS = new Set(["params_schema", "source_run_id"]);

function parseRevealedProposalCard(raw: string | undefined): BankCardSecret | undefined {
  if (typeof raw !== "string" || !raw.startsWith("{")) return undefined;
  try {
    const obj = JSON.parse(raw) as Partial<BankCardSecret>;
    if (!obj || typeof obj !== "object" || typeof obj.card_number !== "string") return undefined;
    return {
      card_number: obj.card_number,
      card_number_formatted: String(obj.card_number_formatted || obj.card_number),
      expiry: String(obj.expiry || ""),
      cvv: String(obj.cvv || ""),
    };
  } catch {
    return undefined;
  }
}
const CONFIDENCE_LABEL: Record<string, string> = {
  get low() { return tr("低"); },
  get medium() { return tr("中"); },
  get high() { return tr("高"); },
};
const CONFIDENCE_TONE: Record<string, "idle" | "ok" | "warn"> = { low: "idle", medium: "warn", high: "ok" };

function parseTagsInput(raw: string | undefined): string[] {
  if (typeof raw !== "string") return [];
  const trimmed = raw.trim();
  if (!trimmed) return [];
  let parts: string[];
  if (trimmed.startsWith("[") && trimmed.endsWith("]")) {
    try {
      const parsed = JSON.parse(trimmed);
      parts = Array.isArray(parsed) ? parsed.map((v) => String(v)) : [trimmed];
    } catch {
      parts = trimmed.split(/[,，、;；]+/);
    }
  } else {
    parts = trimmed.split(/[,，、;；]+/);
  }
  const clean: string[] = [];
  const seen = new Set<string>();
  for (const item of parts) {
    for (const seg of item.split(/[,，、;；]+/)) {
      const tag = seg
        .trim()
        .replace(/^#+/, "")
        .replace(/^[`"' ]+|[`"' ]+$/g, "");
      if (tag && !seen.has(tag.toLowerCase())) {
        seen.add(tag.toLowerCase());
        clean.push(tag);
      }
    }
  }
  return clean;
}

function buildPayloadDraft(payload: Record<string, any> | undefined, kind?: string): Record<string, string> {
  const draft: Record<string, string> = {};
  Object.entries(payload ?? {}).forEach(([k, v]) => {
    if (kind === "source_code" && IMMUTABLE_SOURCE_FIELDS.has(k)) return;
    if (v === null || v === undefined) draft[k] = "";
    else if (k === "tags" && Array.isArray(v)) draft[k] = v.map((item) => String(item).trim()).filter(Boolean).join(", ");
    else if (typeof v === "object") draft[k] = JSON.stringify(v);
    else draft[k] = String(v);
  });
  return draft;
}

function parseProposal(p: Prompt | ProposalRow): ProposalRow {
  const raw = p as unknown as Record<string, any>;
  return {
    id: String(raw.id ?? ""),
    kind: String(raw.kind ?? ""),
    title: String(raw.title ?? ""),
    site: String(raw.site ?? ""),
    summary: String(raw.summary ?? ""),
    agent_label: String(raw.agent_label ?? "jinghong"),
    run_id: String(raw.run_id ?? ""),
    status: String(raw.status ?? "pending"),
    content_hash: String(raw.content_hash ?? ""),
    has_secret: Boolean(raw.has_secret),
    secret_masked: String(raw.secret_masked ?? ""),
    created_at: Number(raw.created_at ?? 0),
    payload: (raw.payload && typeof raw.payload === "object" ? raw.payload : {}) as Record<string, any>,
  };
}

interface ProposalDraftSession {
  /** Field snapshot when editing began (three-way merge base). */
  base: Record<string, string>;
  /** Only fields explicitly edited by this window. */
  edits: Record<string, string>;
  /** Explicit operator choice for same-field conflicts (`"server"` or `"local"`). */
  resolutions: Record<string, "server" | "local">;
}

interface MergedDraftState {
  effective: Record<string, string>;
  isDirty: boolean;
  autoMergedFields: Array<{ key: string; baseVal: string; serverVal: string }>;
  conflictFields: Array<{
    key: string;
    baseVal: string;
    serverVal: string;
    localVal: string;
    resolution?: "server" | "local";
  }>;
  unresolvedConflicts: Array<{
    key: string;
    baseVal: string;
    serverVal: string;
    localVal: string;
  }>;
  localDiffFields: Array<{ key: string; serverVal: string; draftVal: string }>;
}

function computeThreeWayDraft(
  session: ProposalDraftSession | undefined,
  savedDraft: Record<string, string>
): MergedDraftState {
  if (!session) {
    return {
      effective: savedDraft,
      isDirty: false,
      autoMergedFields: [],
      conflictFields: [],
      unresolvedConflicts: [],
      localDiffFields: [],
    };
  }
  const keys = new Set([
    ...Object.keys(savedDraft),
    ...Object.keys(session.base),
    ...Object.keys(session.edits),
  ]);
  const effective: Record<string, string> = {};
  const autoMergedFields: MergedDraftState["autoMergedFields"] = [];
  const conflictFields: MergedDraftState["conflictFields"] = [];
  const unresolvedConflicts: MergedDraftState["unresolvedConflicts"] = [];
  const localDiffFields: MergedDraftState["localDiffFields"] = [];

  for (const key of keys) {
    const baseVal = session.base[key] ?? "";
    const serverVal = savedDraft[key] ?? "";
    const hasLocalEdit = Object.prototype.hasOwnProperty.call(session.edits, key) && session.edits[key] !== baseVal;
    const localVal = hasLocalEdit ? session.edits[key] : baseVal;
    const hasServerChange = serverVal !== baseVal;

    if (!hasLocalEdit && !hasServerChange) {
      effective[key] = serverVal;
    } else if (!hasLocalEdit && hasServerChange) {
      // Another window updated this untouched field -> auto-merge server value, never overwrite it.
      effective[key] = serverVal;
      autoMergedFields.push({ key, baseVal, serverVal });
    } else if (hasLocalEdit && !hasServerChange) {
      effective[key] = localVal;
    } else if (localVal === serverVal) {
      effective[key] = serverVal;
    } else {
      // Same field changed differently on both server and local -> require explicit operator resolution.
      const resolution = session.resolutions[key];
      conflictFields.push({ key, baseVal, serverVal, localVal, resolution });
      if (!resolution) {
        unresolvedConflicts.push({ key, baseVal, serverVal, localVal });
      }
      effective[key] = resolution === "server" ? serverVal : localVal;
    }

    if (effective[key] !== serverVal) {
      localDiffFields.push({ key, serverVal, draftVal: effective[key] });
    }
  }

  return {
    effective,
    isDirty: localDiffFields.length > 0 || unresolvedConflicts.length > 0,
    autoMergedFields,
    conflictFields,
    unresolvedConflicts,
    localDiffFields,
  };
}

export function ReviewView() {
  const localeKey = useLocaleKey();
  const [items, setItems] = useState<ProposalRow[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [conflictById, setConflictById] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [askingSecret, setAskingSecret] = useState(false);
  // Three-way draft session per proposal ID: tracks merge base, only locally edited fields,
  // and explicit same-field conflict resolutions so refreshing after a 409 conflict auto-merges
  // non-overlapping edits from other windows without clobbering them.
  const [draftsById, setDraftsById] = useState<Record<string, ProposalDraftSession>>({});
  const [editingById, setEditingById] = useState<Record<string, boolean>>({});
  const [showDiffById, setShowDiffById] = useState<Record<string, boolean>>({});
  const [docTab, setDocTab] = useState<"preview" | "diff" | "fields">("preview");
  const [baselineState, setBaselineState] = useState<{ proposalId: string; data: ProposalBaseline } | null>(null);
  const [previewModalOpen, setPreviewModalOpen] = useState(false);
  const [kindFilter, setKindFilter] = useState<"all" | "credential" | "document" | "source_code">("all");
  const [siteFilter, setSiteFilter] = useState("all");
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [batchBusy, setBatchBusy] = useState(false);
  const [batchApproveOpen, setBatchApproveOpen] = useState(false);
  const [batchRejectOpen, setBatchRejectOpen] = useState(false);
  const [batchRejectNote, setBatchRejectNote] = useState("");
  const pendingUndo = useReviewUndoQueue((s) => s.pending);
  const inflightUndo = useReviewUndoQueue((s) => s.inflight);
  const paletteOpen = useUi((s) => s.paletteOpen);
  const focusedProposalId = useUi((s) => s.focusedProposalId);
  const clearFocusedProposal = useUi((s) => s.clearFocusedProposal);
  const selectedIdRef = useRef("");
  const focusHandledRef = useRef(focusedProposalId);
  const secret = useSecretReveal();
  selectedIdRef.current = selectedId;

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const data = await get<{ proposals?: Prompt[] }>("/api/proposals?status=pending");
      const list = listOf<Prompt>(data, ["proposals", "items"]).map(parseProposal);
      const validIds = new Set(list.map((p) => p.id));
      setItems(list);
      const wantedId = useUi.getState().focusedProposalId;
      if (wantedId) {
        if (validIds.has(wantedId)) {
          setSelectedId(wantedId);
          setNote("");
          clearFocusedProposal();
        } else {
          if (selectedIdRef.current !== wantedId) {
            toast(tr("该提案已处理或已不存在，已显示当前待审核列表"), true);
          }
          setSelectedId(list[0]?.id ?? "");
          clearFocusedProposal();
        }
      } else {
        setSelectedId((cur) => (cur && validIds.has(cur) ? cur : list[0]?.id ?? ""));
      }
      // Drop cached state only for proposals that are no longer pending; preserve drafts for active ones.
      const prune = <T,>(prev: Record<string, T>) => {
        const next: Record<string, T> = {};
        for (const [id, val] of Object.entries(prev)) {
          if (validIds.has(id)) next[id] = val;
        }
        return next;
      };
      setDraftsById(prune);
      setEditingById(prune);
      setConflictById(prune);
      setShowDiffById(prune);
      setCheckedIds((prev) => prev.filter((id) => validIds.has(id)));
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : tr("提案列表读取失败"));
    } finally {
      setLoading(false);
    }
  }, [clearFocusedProposal]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const onReconcile = (ev: Event) => {
      const detail = (ev as CustomEvent<ProposalReconcileDetail> | undefined)?.detail;
      if (detail?.committed && detail.proposalId) {
        setDraftsById((prev) => {
          if (!prev[detail.proposalId!]) return prev;
          const next = { ...prev };
          delete next[detail.proposalId!];
          return next;
        });
        setEditingById((prev) => {
          if (!prev[detail.proposalId!]) return prev;
          const next = { ...prev };
          delete next[detail.proposalId!];
          return next;
        });
      }
      if (detail?.undone && detail.proposalId) {
        setSelectedId(detail.proposalId);
        if (detail.action === "reject" && detail.note) {
          setNote(detail.note);
        }
        return;
      }
      void load().then(() => {
        if (detail?.proposalId && detail?.conflict) {
          setConflictById((prev) => ({ ...prev, [detail.proposalId!]: detail.conflict! }));
        }
      });
    };
    window.addEventListener("jh:proposals-reconcile", onReconcile);
    return () => window.removeEventListener("jh:proposals-reconcile", onReconcile);
  }, [load]);

  useEffect(() => {
    if (!focusedProposalId) {
      focusHandledRef.current = "";
      return;
    }
    if (focusHandledRef.current === focusedProposalId) return;
    focusHandledRef.current = focusedProposalId;
    void load();
  }, [focusedProposalId, load]);

  const availableSites = useMemo(() => {
    const set = new Set<string>();
    for (const p of items) {
      const s = p.site.trim();
      if (s) set.add(s);
    }
    return Array.from(set).sort((a, b) => a.localeCompare(b));
  }, [items]);

  useEffect(() => {
    if (siteFilter !== "all" && !availableSites.includes(siteFilter)) {
      setSiteFilter("all");
    }
  }, [availableSites, siteFilter]);

  const filteredItems = useMemo(() => {
    return items.filter((p) => {
      if (pendingUndo[p.id] || inflightUndo[p.id]) return false;
      if (kindFilter !== "all" && p.kind !== kindFilter) return false;
      if (siteFilter !== "all" && p.site.trim() !== siteFilter) return false;
      return true;
    });
  }, [items, pendingUndo, inflightUndo, kindFilter, siteFilter]);

  useEffect(() => {
    if (!filteredItems.length) {
      if (selectedId && (pendingUndo[selectedId] || inflightUndo[selectedId])) setSelectedId("");
      return;
    }
    if (
      !selectedId ||
      pendingUndo[selectedId] ||
      inflightUndo[selectedId] ||
      !filteredItems.some((p) => p.id === selectedId)
    ) {
      setSelectedId(filteredItems[0].id);
    }
  }, [filteredItems, pendingUndo, inflightUndo, selectedId]);

  useEffect(() => {
    const visibleIds = new Set(filteredItems.map((p) => p.id));
    setCheckedIds((prev) => {
      const next = prev.filter((id) => visibleIds.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [filteredItems]);

  const checkedSet = useMemo(() => new Set(checkedIds), [checkedIds]);
  const checkedVisibleItems = useMemo(
    () => filteredItems.filter((p) => checkedSet.has(p.id)),
    [filteredItems, checkedSet],
  );
  const checkedCredentialCount = useMemo(
    () => checkedVisibleItems.filter((p) => p.kind === "credential").length,
    [checkedVisibleItems],
  );
  const allVisibleChecked =
    filteredItems.length > 0 && filteredItems.every((p) => checkedSet.has(p.id));

  const toggleChecked = (id: string) => {
    setCheckedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const toggleAllVisible = () => {
    if (allVisibleChecked) {
      const visibleIds = new Set(filteredItems.map((p) => p.id));
      setCheckedIds((prev) => prev.filter((id) => !visibleIds.has(id)));
    } else {
      const next = new Set(checkedIds);
      for (const p of filteredItems) next.add(p.id);
      setCheckedIds(Array.from(next));
    }
  };

  const selected = useMemo(
    () => filteredItems.find((p) => p.id === selectedId) ?? items.find((p) => p.id === selectedId) ?? null,
    [filteredItems, items, selectedId],
  );
  const baseline =
    baselineState && selected && baselineState.proposalId === selected.id ? baselineState.data : null;
  const savedDraft = useMemo(() => buildPayloadDraft(selected?.payload, selected?.kind), [selected]);
  const merged = useMemo(
    () => computeThreeWayDraft(selected ? draftsById[selected.id] : undefined, savedDraft),
    [selected, draftsById, savedDraft]
  );
  const payloadDraft = merged.effective;
  const editing = selected ? Boolean(editingById[selected.id]) : false;
  const conflict = selected ? conflictById[selected.id] ?? "" : "";
  const showDiff = selected ? Boolean(showDiffById[selected.id]) : false;
  const isDirty = merged.isDirty;
  const autoMergedFields = merged.autoMergedFields;
  const conflictFields = merged.conflictFields;
  const unresolvedConflicts = merged.unresolvedConflicts;
  const changedFields = merged.localDiffFields;

  const setEditing = (next: boolean) => {
    if (!selected) return;
    setEditingById((prev) => ({ ...prev, [selected.id]: next }));
  };

  const setConflict = (msg: string) => {
    if (!selected) return;
    setConflictById((prev) => {
      if (!msg) {
        const next = { ...prev };
        delete next[selected.id];
        return next;
      }
      return { ...prev, [selected.id]: msg };
    });
  };

  const updateDraftField = (key: string, value: string) => {
    if (!selected) return;
    setDraftsById((prev) => {
      const existing = prev[selected.id];
      const base = existing ? existing.base : savedDraft;
      const nextEdits = { ...(existing?.edits ?? {}) };
      const nextResolutions = { ...(existing?.resolutions ?? {}) };
      if (value === (base[key] ?? "")) {
        delete nextEdits[key];
        delete nextResolutions[key];
      } else {
        nextEdits[key] = value;
        if ((savedDraft[key] ?? "") !== (base[key] ?? "")) {
          // User explicitly authored a value after seeing server change -> treat as explicit local resolution.
          nextResolutions[key] = "local";
        }
      }
      return {
        ...prev,
        [selected.id]: { base, edits: nextEdits, resolutions: nextResolutions },
      };
    });
  };

  const resolveFieldConflict = (key: string, choice: "server" | "local") => {
    if (!selected) return;
    setDraftsById((prev) => {
      const existing = prev[selected.id];
      if (!existing) return prev;
      return {
        ...prev,
        [selected.id]: {
          ...existing,
          resolutions: { ...existing.resolutions, [key]: choice },
        },
      };
    });
  };

  const clearProposalDraft = (proposalId: string) => {
    setDraftsById((prev) => {
      if (!(proposalId in prev)) return prev;
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
    setEditingById((prev) => {
      if (!(proposalId in prev)) return prev;
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
    setConflictById((prev) => {
      if (!(proposalId in prev)) return prev;
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
    setShowDiffById((prev) => {
      if (!(proposalId in prev)) return prev;
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
  };

  useEffect(() => {
    setNote("");
    setAskingSecret(false);
    setDocTab("preview");
    setBaselineState(null);
    setPreviewModalOpen(false);
  }, [selectedId]);

  const selectedBaselineId = selected?.id ?? "";
  const selectedBaselineKind = selected?.kind ?? "";
  const selectedBaselineHash = selected?.content_hash ?? "";
  useEffect(() => {
    if (!selectedBaselineId || (selectedBaselineKind !== "document" && selectedBaselineKind !== "source_code")) {
      setBaselineState(null);
      setDocTab((cur) => (cur === "diff" ? "preview" : cur));
      return;
    }
    const controller = new AbortController();
    get<{ baseline?: ProposalBaseline | null }>(
      `/api/proposals/${encodeURIComponent(selectedBaselineId)}/baseline`,
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted) return;
        const b = res?.baseline ?? null;
        if (b && b.kind === selectedBaselineKind) {
          setBaselineState({ proposalId: selectedBaselineId, data: b });
        } else {
          setBaselineState(null);
          setDocTab((cur) => (cur === "diff" ? "preview" : cur));
        }
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setBaselineState(null);
        setDocTab((cur) => (cur === "diff" ? "preview" : cur));
      });
    return () => {
      controller.abort();
    };
  }, [selectedBaselineId, selectedBaselineKind, selectedBaselineHash]);

  const cancelEdit = () => {
    if (!selected) return;
    clearProposalDraft(selected.id);
  };

  const reloadLatestProposal = async () => {
    const pid = selected?.id;
    const hadSession = Boolean(pid && draftsById[pid]);
    await load();
    if (pid) {
      setConflictById((prev) => {
        if (!(pid in prev)) return prev;
        const next = { ...prev };
        delete next[pid];
        return next;
      });
      if (hadSession) {
        setShowDiffById((prev) => ({ ...prev, [pid]: true }));
        toast(tr("已刷新服务端最新提案，非冲突字段已自动合并，请核对差异后再保存"));
      }
    }
  };

  const reveal = async () => {
    if (!selected) return;
    const isCardProp = selected.kind === "credential" && String(selected.payload?.kind || "") === "bank_card";
    setAskingSecret(false);
    try {
      const data = await post<{ secret?: string; card_secret?: BankCardSecret }>(
        `/api/proposals/${encodeURIComponent(selected.id)}/reveal`,
        { confirm: true }
      );
      if (isCardProp) {
        if (data?.card_secret && typeof data.card_secret.card_number === "string") {
          secret.show(selected.id, JSON.stringify(data.card_secret));
          toast(tr("已显示完整卡号与 CVV，8 秒后自动隐藏"));
        } else {
          toast(tr("银行卡密钥读取失败"), true);
        }
        return;
      }
      secret.show(selected.id, String(data?.secret ?? tr("（空）")));
      toast(tr("已显示密钥，8 秒后自动隐藏"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("密钥读取失败"), true);
    }
  };

  const savePayload = async () => {
    if (!selected) return;
    if (unresolvedConflicts.length > 0) {
      setShowDiffById((prev) => ({ ...prev, [selected.id]: true }));
      toast(tr("仍有 {0} 个同字段冲突未选择保留版本，请先逐项确认后再保存", unresolvedConflicts.length), true);
      return;
    }
    const payload: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(payloadDraft)) {
      const original = (selected.payload ?? {})[k];
      if ((selected.kind === "document" || selected.kind === "source_code") && k === "tags") {
        payload[k] = parseTagsInput(v);
      } else if (selected.kind === "source_code" && IMMUTABLE_SOURCE_FIELDS.has(k)) {
        continue;
      } else if (selected.kind === "source_code" && (k === "default_use_proxy" || k === "default_use_mail")) {
        const norm = v.trim().toLowerCase();
        if (["true", "1", "yes", "on"].includes(norm)) {
          payload[k] = true;
        } else if (["false", "0", "no", "off", ""].includes(norm)) {
          payload[k] = false;
        } else {
          toast(tr("字段 {0} 需要布尔值（true/false），保存已取消", k), true);
          return;
        }
      } else if (typeof original === "object" && original !== null) {
        try {
          payload[k] = JSON.parse(v);
        } catch {
          toast(tr("字段 {0} 需要合法 JSON 格式，保存已取消", k), true);
          return;
        }
      } else {
        payload[k] = v;
      }
    }
    setBusy(true);
    setConflict("");
    try {
      const nextSummary =
        selected.kind === "document" && typeof payload.summary === "string"
          ? payload.summary
          : selected.kind === "source_code" && typeof payload.description === "string"
          ? payload.description
          : selected.summary;
      const data = await patch<{ proposal?: ProposalRow }>(
        `/api/proposals/${encodeURIComponent(selected.id)}`,
        {
          payload,
          summary: nextSummary,
          expected_hash: selected.content_hash,
        }
      );
      toast(tr("提案已更新"));
      clearProposalDraft(selected.id);
      await load();
      if (data?.proposal?.id) setSelectedId(data.proposal.id);
    } catch (err) {
      const message = err instanceof ApiError ? err.detail : tr("更新失败");
      if (err instanceof ApiError && err.status === 409) {
        setConflict(message);
        setShowDiffById((prev) => ({ ...prev, [selected.id]: true }));
      }
      toast(message, true);
    } finally {
      setBusy(false);
    }
  };

  const approve = async () => {
    if (!selected) return;
    if (isDirty) {
      toast(tr("存在未保存的编辑修改，请先保存载荷或放弃修改后再批准"), true);
      return;
    }
    const target = selected;
    const targetNote = note;
    const queued = useReviewUndoQueue.getState().enqueue({
      proposalId: target.id,
      action: "approve",
      expectedHash: target.content_hash,
      note: targetNote,
      kind: target.kind,
      runId: target.run_id || undefined,
      title: target.title || target.site || target.id,
    });
    if (!queued) return;
    setConflict("");
    // Defer clearing any draft until server confirms commit so Undo / commit failure never loses edits.
    secret.hide(target.id);
    setNote("");
  };

  const reject = async () => {
    if (!selected) return;
    if (!note.trim()) {
      toast(tr("驳回需要填写原因"), true);
      return;
    }
    const target = selected;
    const reason = note.trim();
    const queued = useReviewUndoQueue.getState().enqueue({
      proposalId: target.id,
      action: "reject",
      expectedHash: target.content_hash,
      note: reason,
      kind: target.kind,
      runId: target.run_id || undefined,
      title: target.title || target.site || target.id,
    });
    if (!queued) return;
    setConflict("");
    // Keep unsaved edit drafts intact until server confirms commit (P2-06).
    secret.hide(target.id);
    setNote("");
  };

  const approveRef = useRef(approve);
  approveRef.current = approve;
  const rejectRef = useRef(reject);
  rejectRef.current = reject;

  // Keyboard triage flow: J/K (or ArrowDown/ArrowUp) navigate, A approves, R rejects.
  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      const hasOpenModalDialog =
        typeof document !== "undefined" &&
        Boolean(document.querySelector('[role="dialog"], [aria-modal="true"]'));
      const el = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
      if (
        shouldIgnoreReviewHotkey(
          ev,
          {
            paletteOpen,
            askingSecret,
            batchApproveOpen,
            batchRejectOpen,
            previewModalOpen,
            busy,
            batchBusy,
            editing,
            hasOpenModalDialog,
          },
          el,
        )
      ) {
        return;
      }
      if (!filteredItems.length) return;
      const key = ev.key.toLowerCase();
      if (key === "j" || ev.key === "ArrowDown") {
        ev.preventDefault();
        const curIdx = filteredItems.findIndex((p) => p.id === selectedIdRef.current);
        const nextIdx = curIdx < 0 ? 0 : Math.min(filteredItems.length - 1, curIdx + 1);
        setSelectedId(filteredItems[nextIdx].id);
        setNote("");
      } else if (key === "k" || ev.key === "ArrowUp") {
        ev.preventDefault();
        const curIdx = filteredItems.findIndex((p) => p.id === selectedIdRef.current);
        const prevIdx = curIdx <= 0 ? 0 : curIdx - 1;
        setSelectedId(filteredItems[prevIdx].id);
        setNote("");
      } else if (key === "a") {
        ev.preventDefault();
        void approveRef.current();
      } else if (key === "r") {
        ev.preventDefault();
        void rejectRef.current();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [filteredItems, paletteOpen, askingSecret, batchApproveOpen, batchRejectOpen, previewModalOpen, busy, batchBusy, editing]);

  const runBatchApprove = async () => {
    if (batchBusy || !checkedVisibleItems.length) return;
    const targets = checkedVisibleItems;
    if (targets.length > 100) {
      toast(tr("单次最多批量处理 100 条提案，请分批操作"), true);
      return;
    }
    const dirtyTargets = targets.filter((p) =>
      computeThreeWayDraft(draftsById[p.id], buildPayloadDraft(p.payload, p.kind)).isDirty,
    );
    if (dirtyTargets.length > 0) {
      toast(tr("所选提案中有 {0} 条存在未保存草稿，请先保存或取消编辑后再批量批准", dirtyTargets.length), true);
      return;
    }
    setBatchBusy(true);
    try {
      const res = await post<{
        ok?: boolean;
        approved?: number;
        failed?: number;
        results?: Array<{ proposal_id: string; ok: boolean; detail?: string; proposal?: { run_id?: string } }>;
      }>("/api/proposals/batch-approve", {
        items: targets.map((p) => ({ proposal_id: p.id, expected_hash: p.content_hash })),
        note: "",
      });
      const allResults = res?.results ?? [];
      const succeeded = allResults.filter((r) => r.ok);
      const failedItems = allResults.filter((r) => !r.ok);
      for (const r of succeeded) {
        const match = targets.find((p) => p.id === r.proposal_id);
        clearProposalDraft(r.proposal_id);
        secret.hide(r.proposal_id);
        useEvents.getState().markProposalResolved(r.proposal_id, match?.run_id || r.proposal?.run_id || undefined);
      }
      const okCount = Number(res?.approved ?? succeeded.length);
      const failCount = Number(res?.failed ?? failedItems.length);
      setBatchApproveOpen(false);
      if (failCount > 0) {
        const firstDetail = failedItems.find((r) => r.detail)?.detail;
        toast(
          firstDetail
            ? tr("批量批准完成：成功 {0} 条，失败 {1} 条（{2}）", okCount, failCount, firstDetail)
            : tr("批量批准完成：成功 {0} 条，失败 {1} 条", okCount, failCount),
          true,
        );
        setCheckedIds(failedItems.map((r) => r.proposal_id));
      } else {
        toast(tr("已批量批准 {0} 条提案", okCount));
        setCheckedIds([]);
      }
      await load();
      window.dispatchEvent(new Event("jh:proposals-changed"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("批量批准失败"), true);
    } finally {
      setBatchBusy(false);
    }
  };

  const runBatchReject = async () => {
    if (batchBusy || !checkedVisibleItems.length) return;
    const reason = batchRejectNote.trim();
    if (!reason) {
      toast(tr("驳回需要填写原因"), true);
      return;
    }
    const targets = checkedVisibleItems;
    if (targets.length > 100) {
      toast(tr("单次最多批量处理 100 条提案，请分批操作"), true);
      return;
    }
    setBatchBusy(true);
    try {
      const res = await post<{
        ok?: boolean;
        rejected?: number;
        failed?: number;
        results?: Array<{ proposal_id: string; ok: boolean; detail?: string; proposal?: { run_id?: string } }>;
      }>("/api/proposals/batch-reject", {
        items: targets.map((p) => ({ proposal_id: p.id, expected_hash: p.content_hash })),
        note: reason,
      });
      const allResults = res?.results ?? [];
      const succeeded = allResults.filter((r) => r.ok);
      const failedItems = allResults.filter((r) => !r.ok);
      for (const r of succeeded) {
        const match = targets.find((p) => p.id === r.proposal_id);
        clearProposalDraft(r.proposal_id);
        secret.hide(r.proposal_id);
        useEvents.getState().markProposalResolved(r.proposal_id, match?.run_id || r.proposal?.run_id || undefined);
      }
      const okCount = Number(res?.rejected ?? succeeded.length);
      const failCount = Number(res?.failed ?? failedItems.length);
      setBatchRejectOpen(false);
      setBatchRejectNote("");
      if (failCount > 0) {
        const firstDetail = failedItems.find((r) => r.detail)?.detail;
        toast(
          firstDetail
            ? tr("批量驳回完成：成功 {0} 条，失败 {1} 条（{2}）", okCount, failCount, firstDetail)
            : tr("批量驳回完成：成功 {0} 条，失败 {1} 条", okCount, failCount),
          true,
        );
        setCheckedIds(failedItems.map((r) => r.proposal_id));
      } else {
        toast(tr("已批量驳回 {0} 条提案", okCount));
        setCheckedIds([]);
      }
      await load();
      window.dispatchEvent(new Event("jh:proposals-changed"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("批量驳回失败"), true);
    } finally {
      setBatchBusy(false);
    }
  };

  const topbarStatus = useMemo(
    () =>
      items.length > 0 ? (
        <Pill tone="warn" className="font-mono tabular-nums">
          {items.length}
        </Pill>
      ) : null,
    [items.length]
  );
  const topbarActions = useMemo(
    () => (
      <IconButton label={tr("刷新待审核列表")} onClick={load}>
        <RefreshCw size={14} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
      </IconButton>
    ),
    [load, loading, localeKey]
  );
  const topbarSlot = useMemo(
    () => ({ status: topbarStatus, actions: topbarActions }),
    [topbarStatus, topbarActions]
  );
  useTopbarSlot(topbarSlot);

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[280px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[auto_minmax(min-content,1fr)] max-[980px]:overflow-y-auto">
      <aside
        aria-label={tr("待审核")}
        className="flex min-h-0 flex-col border-r border-[var(--jh-line)] bg-[var(--jh-sidebar)] max-[980px]:max-h-[300px] max-[980px]:border-b max-[980px]:border-r-0"
      >
        {items.length > 0 && (
          <div className="flex flex-none flex-col gap-1.5 border-b border-[var(--jh-line)] p-2.5">
            <Segment
              value={kindFilter}
              onChange={(v) => setKindFilter(v)}
              options={[
                { value: "all", label: tr("全部") },
                { value: "credential", label: tr("凭据") },
                { value: "document", label: tr("文档") },
                { value: "source_code", label: tr("源码") },
              ]}
            />
            <div className="flex items-center gap-1.5">
              {availableSites.length > 0 && (
                <Select
                  value={siteFilter}
                  onChange={(v) => setSiteFilter(v)}
                  ariaLabel={tr("按站点筛选提案")}
                  size="xs"
                  className="min-w-0 flex-1"
                  options={[
                    { value: "all", label: tr("全部站点") },
                    ...availableSites.map((s) => ({ value: s, label: s })),
                  ]}
                />
              )}
              <span className="ml-auto shrink-0 font-mono text-[10px] tabular-nums text-tx3">
                {filteredItems.length}/{items.length}
              </span>
            </div>
            {checkedVisibleItems.length > 0 && (
              <div className="flex flex-wrap items-center gap-1 rounded-md border border-accent/30 bg-accent/8 px-2 py-1.5">
                <span className="text-[10px] font-medium text-tx">
                  {tr("已选 {0} 条提案", checkedVisibleItems.length)}
                </span>
                <div className="ml-auto flex flex-wrap items-center gap-1">
                  <Button size="sm" variant="amber" className="h-6 px-2 text-[10px]" disabled={batchBusy || busy} onClick={() => setBatchApproveOpen(true)}>
                    <Check size={11} strokeWidth={2} />
                    {batchBusy ? tr("处理中…") : tr("批量批准 ({0})", checkedVisibleItems.length)}
                  </Button>
                  <Button size="sm" className="h-6 px-2 text-[10px]" disabled={batchBusy || busy} onClick={() => setBatchRejectOpen(true)}>
                    <X size={11} strokeWidth={2} />
                    {tr("批量驳回 ({0})", checkedVisibleItems.length)}
                  </Button>
                  <button
                    type="button"
                    onClick={() => setCheckedIds([])}
                    className="px-1 text-[10px] text-tx3 hover:text-tx"
                  >
                    {tr("取消选择")}
                  </button>
                </div>
              </div>
            )}
          </div>
        )}

        <div className="min-h-0 flex-1 overflow-auto p-2">
          {loading && <p className="p-2 text-[11px] text-tx3">{tr("正在读取提案…")}</p>}
          {!loading && !items.length && <EmptyState compact icon={CircleCheck} title={tr("暂无待审核提案")} desc={tr("jinghong 提交凭据、文档或源码时会出现在这里。")} />}
          {!loading && items.length > 0 && filteredItems.length > 0 && (
            <div className="mb-1.5 flex items-center gap-2 border-b border-line/80 px-1.5 pb-1.5 text-[10.5px] text-tx3">
              <Checkbox
                checked={allVisibleChecked}
                onChange={toggleAllVisible}
                label={tr("全选当前列表")}
              />
              <button type="button" onClick={toggleAllVisible} className="hover:text-tx">
                {tr("全选当前列表")}
              </button>
            </div>
          )}
          {!loading && items.length > 0 && !filteredItems.length && (
            <p className="p-3 text-center text-[11px] text-tx3">{tr("当前筛选条件下没有待审核提案")}</p>
          )}
          <AnimatePresence initial={false}>
            {filteredItems.map((p) => {
              const hasLocalDraft = computeThreeWayDraft(draftsById[p.id], buildPayloadDraft(p.payload, p.kind)).isDirty;
              const isChecked = checkedSet.has(p.id);
              return (
                <motion.div
                  key={p.id}
                  layout="position"
                  initial={{ opacity: 0, y: -4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, x: -14, height: 0, marginBottom: 0, overflow: "hidden" }}
                  transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
                  className={`mb-1.5 flex items-start gap-2 rounded-[9px] border px-2.5 py-2 transition-colors hover:bg-[var(--jh-hover)]/70 ${
                    selectedId === p.id ? "border-[var(--jh-amber-line)] bg-[var(--jh-elevated)] shadow-[var(--jh-sheen)]" : "border-transparent hover:border-[var(--jh-line)]"
                  }`}
                >
                  <div className="pt-0.5" onClick={(e) => e.stopPropagation()}>
                    <Checkbox
                      checked={isChecked}
                      onChange={() => toggleChecked(p.id)}
                      label={tr("选择提案 {0}", p.title || p.id)}
                    />
                  </div>
                  <button
                    type="button"
                    onClick={() => setSelectedId(p.id)}
                    className="min-w-0 flex-1 text-left"
                  >
                    <span className="flex items-center gap-1.5">
                      <Pill tone="idle">{KIND_LABEL[p.kind] ?? p.kind}</Pill>
                      {hasLocalDraft && <Pill tone="warn">{tr("草稿")}</Pill>}
                      <span className="ml-auto font-mono text-[9.5px] text-tx3">{fmtRelative(p.created_at)}</span>
                    </span>
                    <b className="mt-1.5 block truncate text-[11.5px] font-medium text-tx">{p.title}</b>
                    <span className="block truncate text-[10px] text-tx3">
                      {p.agent_label}
                      {p.run_id ? ` · ${p.run_id}` : ""}
                    </span>
                  </button>
                </motion.div>
              );
            })}
          </AnimatePresence>
        </div>
      </aside>

      <div className="min-h-0 min-w-0 overflow-y-auto px-5 py-5 max-[720px]:px-3 max-[720px]:py-4">
        <div className="mx-auto flex w-full max-w-[820px] flex-col gap-3">
          {error && (
            <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
              {error}
              <button type="button" className="ml-2 underline" onClick={load}>
                {tr("重试")}
              </button>
            </div>
          )}
          {!items.length && !loading && (
            <div className="jh-surface rounded-[11px] p-6">
              <EmptyState icon={CircleCheck} title={tr("暂无待审核提案")} desc={tr("jinghong 提交凭据、文档或源码时会出现在这里。")} />
            </div>
          )}
          {!selected && !loading && items.length > 0 && (
            <div className="jh-surface rounded-[11px] p-4">
              <EmptyState icon={CircleCheck} title={tr("选择提案开始核对")} />
            </div>
          )}
          {selected && (
            <div className="jh-surface mx-auto flex w-full max-w-[820px] flex-col rounded-[12px] p-4 sm:p-5">
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <Pill tone={selected.kind === "credential" ? "accent" : selected.kind === "document" ? "warn" : "idle"}>
                  {tr("{0}提案", KIND_LABEL[selected.kind] ?? selected.kind)}
                </Pill>
                {selected.site ? (
                  <span className="min-w-0 truncate font-mono text-[10.5px] text-tx3">{selected.site}</span>
                ) : null}
                <span className="flex-1" />
                {conflict || unresolvedConflicts.length > 0 ? (
                  <Pill tone="err">{bilingual("版本冲突", "Conflict")}</Pill>
                ) : isDirty ? (
                  <Pill tone="warn">{bilingual("有未保存修改", "Unsaved")}</Pill>
                ) : (
                  <Pill tone="ok">{tr("一致")}</Pill>
                )}
              </div>
              <h3 className="mb-1 break-words text-[15px] font-semibold tracking-[-.01em] text-tx">
                {selected.title || `${KIND_LABEL[selected.kind] ?? selected.kind} · ${selected.site || selected.id}`}
              </h3>
              <div className="mb-2 flex flex-wrap items-center gap-2 text-[10px] text-tx3">
                <span className="min-w-0 truncate font-mono" title={selected.content_hash}>
                  SHA-256: {selected.content_hash}
                </span>
                <Pill tone="idle">{selected.status}</Pill>
              </div>
              <div className="mb-3 flex flex-wrap items-center gap-1.5 text-[10.5px] leading-relaxed text-tx3">
                <span>{selected.summary || tr("jinghong 未填写摘要。")}</span>
                {selected.run_id ? (
                  <button
                    type="button"
                    onClick={() => useUi.getState().openRun(selected.run_id)}
                    title={tr("跳转到来源会话")}
                    className="inline-flex items-center gap-1 rounded border border-line bg-panel2/80 px-1.5 py-0.5 font-mono text-[10px] text-accent transition-colors hover:border-accent/40 hover:bg-accent/10"
                  >
                    <span>{tr("来源")} {selected.run_id}</span>
                    <ExternalLink size={10} strokeWidth={1.8} />
                  </button>
                ) : null}
              </div>

              {selected.kind === "credential" && (() => {
                const isCardProp = String(selected.payload?.kind || "") === "bank_card";
                const revealedCard = isCardProp ? parseRevealedProposalCard(secret.shown[selected.id]) : undefined;
                const cardVisible = Boolean(revealedCard);
                const cardExpiresAt = secret.expiresAt[selected.id];
                if (isCardProp) {
                  return (
                    <div className="mb-2 flex flex-col gap-1">
                      <span className="text-[10px] text-tx3">{tr("待写入的银行卡凭据")}</span>
                      <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-bg/60 px-2.5 py-2">
                        <CreditCard size={14} strokeWidth={1.7} className="shrink-0 text-amber" />
                        <code
                          className={cn(
                            "font-mono text-[11.5px] tracking-[.04em] tabular-nums",
                            cardVisible ? "font-semibold text-amber" : "text-tx"
                          )}
                        >
                          {cardVisible
                            ? revealedCard?.card_number_formatted || revealedCard?.card_number
                            : String(selected.payload?.card_masked || "•••• •••• •••• ••••")}
                        </code>
                        <span className="text-tx3/60">·</span>
                        <span className="font-mono text-[11px] text-tx2 tabular-nums">
                          {tr("有效期")} {revealedCard?.expiry || String(selected.payload?.card_expiry || "—")}
                        </span>
                        <span className="text-tx3/60">·</span>
                        <span className="font-mono text-[11px] tabular-nums">
                          <span className="text-tx3">CVV </span>
                          <span className={cardVisible ? "font-semibold text-amber" : "text-tx3"}>
                            {cardVisible ? revealedCard?.cvv || "—" : "•••"}
                          </span>
                        </span>
                        <IconButton
                          label={cardVisible ? tr("立即隐藏银行卡明文") : tr("显示完整卡号与 CVV")}
                          onClick={() => (cardVisible ? secret.hide(selected.id) : setAskingSecret(true))}
                          className={cn("shrink-0", cardVisible && "text-amber")}
                        >
                          {cardVisible ? <EyeOff size={14} strokeWidth={1.7} /> : <Eye size={14} strokeWidth={1.7} />}
                        </IconButton>
                        {cardVisible && cardExpiresAt && (
                          <RevealCountdown expiresAt={cardExpiresAt} className="font-mono text-[10px] text-amber tabular-nums" />
                        )}
                      </div>
                      <span className="text-[9.5px] text-tx3">{tr("显示即写审计日志，8 秒后自动隐藏；需先二次确认。")}</span>
                    </div>
                  );
                }
                const revealedKey = secret.shown[selected.id];
                const isRevealed = typeof revealedKey === "string";
                return (
                  <div className="mb-3 flex flex-col gap-1.5">
                    <div className="flex flex-wrap items-center gap-2 rounded-[10px] border border-amber/35 bg-amber/5 px-3 py-2.5">
                      <div className="min-w-0 flex-1">
                        <div className="text-[9.5px] text-tx3">{tr("待写入的密钥值")}</div>
                        <code
                          className={cn(
                            "mt-1 block font-mono text-[11.5px] tracking-[.06em] text-tx",
                            isRevealed ? "break-all" : "truncate"
                          )}
                          title={isRevealed ? tr("正在显示明文") : tr("已隐藏")}
                        >
                          {isRevealed ? revealedKey || tr("（空）") : selected.secret_masked || "••••••••••••"}
                        </code>
                      </div>
                      {isRevealed ? (
                        <span className="flex shrink-0 items-center gap-1.5">
                          <RevealCountdown
                            expiresAt={secret.expiresAt[selected.id]}
                            className="font-mono text-[10px] tabular-nums text-amber"
                          />
                          <Button size="sm" onClick={() => secret.hide(selected.id)}>
                            <EyeOff size={12} strokeWidth={1.7} />
                            {tr("隐藏")}
                          </Button>
                        </span>
                      ) : (
                        <Button size="sm" className="shrink-0" onClick={() => setAskingSecret(true)}>
                          <Eye size={12} strokeWidth={1.7} />
                          {tr("二次确认显示 (8s)")}
                        </Button>
                      )}
                    </div>
                    <span className="text-[9.5px] text-tx3">{tr("显示即写审计日志，8 秒后自动隐藏；需先二次确认。")}</span>
                  </div>
                );
              })()}

              {selected.kind === "source_code" ? (() => {
                const srcTitle = payloadDraft.title || selected.title;
                const srcSite = payloadDraft.site || selected.site;
                const srcFile = payloadDraft.filename || String(selected.payload?.filename ?? "script.py");
                const srcLang = payloadDraft.language || String(selected.payload?.language ?? "python");
                const srcDesc = payloadDraft.description ?? selected.summary;
                const srcCode = payloadDraft.code ?? String(selected.payload?.code ?? "");
                const srcTags = parseTagsInput(payloadDraft.tags);
                const rawSchema = selected.payload?.params_schema as
                  | { params?: Array<{ name: string; cli_flag?: string; env_var?: string; required?: boolean }>; syntax_error?: string }
                  | undefined;
                const rawParams = rawSchema?.params ?? [];
                const srcSyntaxError = typeof rawSchema?.syntax_error === "string" ? rawSchema.syntax_error.trim() : "";
                const hasSrcBaseline = Boolean(baseline && baseline.kind === "source_code");
                const srcTab: "preview" | "diff" | "fields" =
                  docTab === "diff" && !hasSrcBaseline ? "preview" : docTab;
                return (
                  <div className="mb-2.5 flex flex-col gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <div
                        role="tablist"
                        aria-label={tr("源码审批视图")}
                        className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-bg/70 p-0.5"
                      >
                        <button
                          type="button"
                          role="tab"
                          aria-selected={srcTab === "preview"}
                          onClick={() => setDocTab("preview")}
                          className={cn(
                            "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                            srcTab === "preview" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                          )}
                        >
                          <Code2 size={12} strokeWidth={1.7} />
                          {tr("源码预览")}
                        </button>
                        {hasSrcBaseline && baseline && (
                          <button
                            type="button"
                            role="tab"
                            data-review-diff-tab
                            aria-selected={srcTab === "diff"}
                            onClick={() => setDocTab("diff")}
                            className={cn(
                              "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                              srcTab === "diff" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                            )}
                          >
                            <GitCompareArrows size={12} strokeWidth={1.7} />
                            {tr("版本对比")}
                            <span className="rounded bg-accent/12 px-1 font-mono text-[9.5px] text-accent">
                              v{baseline.version}
                            </span>
                          </button>
                        )}
                        <button
                          type="button"
                          role="tab"
                          aria-selected={srcTab === "fields"}
                          onClick={() => setDocTab("fields")}
                          className={cn(
                            "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                            srcTab === "fields" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                          )}
                        >
                          <FileText size={12} strokeWidth={1.7} />
                          {tr("字段与编辑")}
                        </button>
                      </div>
                      <span className="flex-1" />
                      {srcTab === "fields" && (
                        editing ? (
                          <>
                            <Button size="sm" onClick={cancelEdit} disabled={busy}>
                              {tr("取消")}
                            </Button>
                            <Button
                              size="sm"
                              variant="primary"
                              onClick={savePayload}
                              disabled={busy || unresolvedConflicts.length > 0}
                            >
                              {tr("保存载荷")}
                            </Button>
                          </>
                        ) : (
                          <Button size="sm" onClick={() => setEditing(true)}>
                            {tr("编辑")}
                          </Button>
                        )
                      )}
                    </div>

                    {srcTab === "preview" ? (
                      <div className="overflow-hidden rounded-[8px] border border-line bg-bg/70">
                        <div className="flex flex-wrap items-center gap-1.5 border-b border-line bg-panel2/50 px-3 py-2">
                          <span className="min-w-0 flex-1 truncate text-[12px] font-semibold text-tx" title={srcTitle}>
                            {srcTitle}
                          </span>
                          {baseline && baseline.kind === "source_code" && (
                            <button
                              type="button"
                              onClick={() => setDocTab("diff")}
                              className="inline-flex items-center gap-1 rounded border border-accent/35 bg-accent/10 px-1.5 py-0.5 text-[10px] font-medium text-accent hover:bg-accent/18"
                            >
                              <GitCompareArrows size={10} />
                              {baseline.match_kind === "exact"
                                ? tr("对比已有 v{0}", baseline.version)
                                : tr("对比同站点 v{0}", baseline.version)}
                            </button>
                          )}
                          {isDirty && <Pill tone="warn">{tr("未保存草稿")}</Pill>}
                          {srcSite && <Pill tone="idle">{srcSite}</Pill>}
                          <Pill tone="idle">{srcFile}</Pill>
                          <Pill tone="accent">{srcLang}</Pill>
                        </div>
                        {(srcDesc || srcTags.length > 0 || rawParams.length > 0 || srcSyntaxError) && (
                          <div className="flex flex-col gap-1.5 border-b border-line/70 bg-panel/40 px-3 py-2 text-[11px] text-tx2">
                            {srcDesc && <p className="leading-relaxed">{srcDesc}</p>}
                            <div className="flex flex-wrap items-center gap-1.5">
                              {srcSyntaxError ? (
                                <Pill tone="err">{srcSyntaxError}</Pill>
                              ) : (
                                <Pill tone="ok">{tr("动态参数")} {rawParams.length}</Pill>
                              )}
                              {rawParams.slice(0, 8).map((pm) => (
                                <span
                                  key={pm.name}
                                  className="rounded border border-line bg-bg px-1.5 py-0.5 font-mono text-[9.5px] text-tx2"
                                >
                                  {pm.cli_flag || pm.env_var || pm.name}
                                  {pm.required ? "*" : ""}
                                </span>
                              ))}
                              {srcTags.map((tag) => (
                                <span
                                  key={tag}
                                  className="rounded bg-accent/10 px-1.5 py-0.5 font-mono text-[9.5px] text-accent"
                                >
                                  #{tag}
                                </span>
                              ))}
                            </div>
                          </div>
                        )}
                        <pre className="max-h-[420px] overflow-auto px-4 py-3 font-mono text-[11px] leading-[1.6] text-tx">
                          {srcCode || tr("（源码为空）")}
                        </pre>
                      </div>
                    ) : srcTab === "diff" && baseline && baseline.kind === "source_code" ? (
                      <div className="flex flex-col gap-2" data-review-baseline-diff>
                        <div className="flex flex-wrap items-center gap-2 rounded-[8px] border border-line bg-panel2/50 px-3 py-2 text-[11px]">
                          <GitCompareArrows size={13} className="shrink-0 text-accent" aria-hidden="true" />
                          <span className="min-w-0 flex-1 truncate text-tx2">
                            {baseline.match_kind === "exact"
                              ? tr("对比已有版本：{0} (v{1})", baseline.title || baseline.filename || baseline.id, baseline.version)
                              : tr("对比同站点最近版本：{0} (v{1})", baseline.title || baseline.filename || baseline.id, baseline.version)}
                          </span>
                          <button
                            type="button"
                            onClick={() => useUi.getState().openSource(baseline.id)}
                            className="inline-flex shrink-0 items-center gap-1 rounded border border-line bg-bg/80 px-2 py-0.5 text-[10px] text-tx2 hover:border-line-strong hover:text-tx"
                          >
                            {tr("查看原版本")}
                            <ExternalLink size={10} />
                          </button>
                        </div>
                        <TextDiffView
                          oldText={baseline.code ?? ""}
                          newText={srcCode}
                          oldLabel={`${baseline.filename || baseline.title} (v${baseline.version})`}
                          newLabel={`${srcFile} (${tr("本次提案")})`}
                        />
                      </div>
                    ) : (
                      <div className="grid grid-cols-1 gap-1.5">
                        {Object.entries(payloadDraft)
                          .filter(([k]) => !IMMUTABLE_SOURCE_FIELDS.has(k))
                          .map(([k, v]) => (
                            <label key={k} className="flex flex-col gap-1">
                              <span className="font-mono text-[9.5px] text-tx3">{k}</span>
                              {k === "code" ? (
                                <Textarea
                                  rows={14}
                                  readOnly={!editing}
                                  value={v}
                                  onChange={(e) => updateDraftField(k, e.target.value)}
                                  className={cn("font-mono text-[11px]", !editing && "bg-bg/50 text-tx2")}
                                />
                              ) : k === "default_use_proxy" || k === "default_use_mail" ? (
                                <div className="flex items-center gap-2 py-1">
                                  <Switch
                                    on={["true", "1", "yes", "on"].includes(v.trim().toLowerCase())}
                                    disabled={!editing}
                                    onToggle={() => {
                                      if (!editing) return;
                                      const cur = ["true", "1", "yes", "on"].includes(v.trim().toLowerCase());
                                      updateDraftField(k, cur ? "false" : "true");
                                    }}
                                    label={k}
                                  />
                                  <span className="text-[11px] text-tx2">
                                    {["true", "1", "yes", "on"].includes(v.trim().toLowerCase()) ? tr("已启用") : tr("未启用")}
                                  </span>
                                </div>
                              ) : (
                                <Input
                                  value={v}
                                  readOnly={!editing}
                                  onChange={(e) => updateDraftField(k, e.target.value)}
                                  className={editing ? "" : "border-transparent bg-transparent px-0 hover:border-transparent focus:border-transparent focus:shadow-none"}
                                />
                              )}
                            </label>
                          ))}
                      </div>
                    )}
                  </div>
                );
              })() : selected.kind === "document" ? (() => {
                const docTitle = payloadDraft.title || selected.title;
                const docSite = payloadDraft.site || selected.site;
                const docSummary = payloadDraft.summary ?? selected.summary;
                const docConfidence = (payloadDraft.confidence || String(selected.payload?.confidence ?? "medium")).toLowerCase();
                const docTags = parseTagsInput(payloadDraft.tags);
                const docBody = payloadDraft.body_md ?? String(selected.payload?.body_md ?? "");
                const hasDocBaseline = Boolean(baseline && baseline.kind === "document");
                const effectiveDocTab: "preview" | "diff" | "fields" =
                  docTab === "diff" && !hasDocBaseline ? "preview" : docTab;
                return (
                  <div className="mb-2.5 flex flex-col gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <div
                        role="tablist"
                        aria-label={tr("文档审批视图")}
                        className="inline-flex items-center gap-1 rounded-[7px] border border-line bg-bg/70 p-0.5"
                      >
                        <button
                          type="button"
                          role="tab"
                          aria-selected={effectiveDocTab === "preview"}
                          onClick={() => setDocTab("preview")}
                          className={cn(
                            "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                            effectiveDocTab === "preview" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                          )}
                        >
                          <FileText size={12} strokeWidth={1.7} />
                          {tr("文档预览")}
                        </button>
                        {hasDocBaseline && baseline && (
                          <button
                            type="button"
                            role="tab"
                            data-review-diff-tab
                            aria-selected={effectiveDocTab === "diff"}
                            onClick={() => setDocTab("diff")}
                            className={cn(
                              "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                              effectiveDocTab === "diff" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                            )}
                          >
                            <GitCompareArrows size={12} strokeWidth={1.7} />
                            {tr("版本对比")}
                            <span className="rounded bg-accent/12 px-1 font-mono text-[9.5px] text-accent">
                              v{baseline.version}
                            </span>
                          </button>
                        )}
                        <button
                          type="button"
                          role="tab"
                          aria-selected={effectiveDocTab === "fields"}
                          onClick={() => setDocTab("fields")}
                          className={cn(
                            "inline-flex h-6 items-center gap-1.5 rounded-[5px] px-2.5 text-[11px] font-medium transition-colors",
                            effectiveDocTab === "fields" ? "bg-panel text-tx shadow-xs" : "text-tx3 hover:text-tx"
                          )}
                        >
                          <Code2 size={12} strokeWidth={1.7} />
                          {tr("字段与编辑")}
                        </button>
                      </div>
                      <span className="flex-1" />
                      {effectiveDocTab === "preview" ? (
                        <Button size="sm" onClick={() => setPreviewModalOpen(true)}>
                          <Maximize2 size={12} strokeWidth={1.7} />
                          {tr("全屏预览")}
                        </Button>
                      ) : effectiveDocTab === "fields" ? (
                        editing ? (
                          <>
                            <Button size="sm" onClick={cancelEdit} disabled={busy}>
                              {tr("取消")}
                            </Button>
                            <Button
                              size="sm"
                              variant="primary"
                              onClick={savePayload}
                              disabled={busy || unresolvedConflicts.length > 0}
                              title={unresolvedConflicts.length > 0 ? tr("请先解决同字段冲突后再保存") : undefined}
                            >
                              {tr("保存载荷")}
                            </Button>
                          </>
                        ) : (
                          <Button size="sm" onClick={() => setEditing(true)}>
                            {tr("编辑")}
                          </Button>
                        )
                      ) : null}
                    </div>

                    {effectiveDocTab === "preview" ? (
                      <div className="overflow-hidden rounded-[8px] border border-line bg-bg/70">
                        <div className="flex flex-wrap items-center gap-1.5 border-b border-line bg-panel2/50 px-3 py-2">
                          <span className="min-w-0 flex-1 truncate text-[12px] font-semibold text-tx" title={docTitle}>
                            {docTitle}
                          </span>
                          {baseline && baseline.kind === "document" && (
                            <button
                              type="button"
                              onClick={() => setDocTab("diff")}
                              className="inline-flex items-center gap-1 rounded border border-accent/35 bg-accent/10 px-1.5 py-0.5 text-[10px] font-medium text-accent hover:bg-accent/18"
                            >
                              <GitCompareArrows size={10} />
                              {baseline.match_kind === "exact"
                                ? tr("对比已有 v{0}", baseline.version)
                                : tr("对比同站点 v{0}", baseline.version)}
                            </button>
                          )}
                          {isDirty && <Pill tone="warn">{tr("未保存草稿")}</Pill>}
                          {docSite && <Pill tone="idle">{docSite}</Pill>}
                          <Pill tone={CONFIDENCE_TONE[docConfidence] ?? "idle"}>
                            {tr("置信度")} {CONFIDENCE_LABEL[docConfidence] ?? docConfidence}
                          </Pill>
                        </div>
                        {(docSummary || docTags.length > 0) && (
                          <div className="flex flex-col gap-1.5 border-b border-line/70 bg-panel/40 px-3 py-2 text-[11px] text-tx2">
                            {docSummary && <p className="leading-relaxed">{docSummary}</p>}
                            {docTags.length > 0 && (
                              <div className="flex flex-wrap gap-1">
                                {docTags.map((tag) => (
                                  <span
                                    key={tag}
                                    className="rounded bg-accent/10 px-1.5 py-0.5 font-mono text-[9.5px] text-accent"
                                  >
                                    #{tag}
                                  </span>
                                ))}
                              </div>
                            )}
                          </div>
                        )}
                        <div className="max-h-[380px] overflow-auto px-4 py-3 text-[12px] leading-[1.75] text-tx">
                          <DocMarkdown text={docBody || tr("_（正文为空）_")} />
                        </div>
                      </div>
                    ) : effectiveDocTab === "diff" && baseline && baseline.kind === "document" ? (
                      <div className="flex flex-col gap-2" data-review-baseline-diff>
                        <div className="flex flex-wrap items-center gap-2 rounded-[8px] border border-line bg-panel2/50 px-3 py-2 text-[11px]">
                          <GitCompareArrows size={13} className="shrink-0 text-accent" aria-hidden="true" />
                          <span className="min-w-0 flex-1 truncate text-tx2">
                            {baseline.match_kind === "exact"
                              ? tr("对比已有版本：{0} (v{1})", baseline.title || baseline.id, baseline.version)
                              : tr("对比同站点最近版本：{0} (v{1})", baseline.title || baseline.id, baseline.version)}
                          </span>
                          <button
                            type="button"
                            onClick={() => useUi.getState().openDocument(baseline.id)}
                            className="inline-flex shrink-0 items-center gap-1 rounded border border-line bg-bg/80 px-2 py-0.5 text-[10px] text-tx2 hover:border-line-strong hover:text-tx"
                          >
                            {tr("查看原版本")}
                            <ExternalLink size={10} />
                          </button>
                        </div>
                        <TextDiffView
                          oldText={baseline.body_md ?? ""}
                          newText={docBody}
                          oldLabel={`${baseline.title} (v${baseline.version})`}
                          newLabel={`${docTitle} (${tr("本次提案")})`}
                        />
                      </div>
                    ) : (
                      <div className="grid grid-cols-1 gap-1.5">
                        {Object.keys(payloadDraft).length === 0 && (
                          <p className="text-[10.5px] text-tx3">{tr("该提案没有可编辑字段。")}</p>
                        )}
                        {Object.entries(payloadDraft).map(([k, v]) => (
                          <label key={k} className="flex flex-col gap-1">
                            <span className="font-mono text-[9.5px] text-tx3">{k}</span>
                            {k === "body_md" ? (
                              <Textarea
                                rows={12}
                                readOnly={!editing}
                                value={v}
                                onChange={(e) => updateDraftField(k, e.target.value)}
                                className={cn("font-mono text-[11px]", !editing && "bg-bg/50 text-tx2")}
                              />
                            ) : (
                              <Input
                                value={v}
                                readOnly={!editing}
                                onChange={(e) => updateDraftField(k, e.target.value)}
                                className={editing ? "" : "border-transparent bg-transparent px-0"}
                              />
                            )}
                          </label>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })() : (
                <div className="mb-3 flex flex-col gap-1.5">
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] font-medium uppercase tracking-wide text-tx3">
                      {tr("提案载荷")} (PAYLOAD)
                    </span>
                    <span className="flex-1" />
                    {editing ? (
                      <>
                        <Button size="sm" onClick={cancelEdit} disabled={busy}>
                          {tr("取消")}
                        </Button>
                        <Button
                          size="sm"
                          variant="primary"
                          onClick={savePayload}
                          disabled={busy || unresolvedConflicts.length > 0}
                          title={unresolvedConflicts.length > 0 ? tr("请先解决同字段冲突后再保存") : undefined}
                        >
                          {tr("保存载荷")}
                        </Button>
                      </>
                    ) : (
                      <Button size="sm" onClick={() => setEditing(true)}>
                        {tr("编辑")}
                      </Button>
                    )}
                  </div>
                  <div className="overflow-hidden rounded-[9px] border border-line">
                    {Object.keys(payloadDraft).length === 0 && (
                      <p className="px-3 py-2 text-[10.5px] text-tx3">{tr("该提案没有可编辑字段。")}</p>
                    )}
                    {Object.entries(payloadDraft).map(([k, v]) => {
                      const lockedField = selected.kind === "credential" && IMMUTABLE_CRED_FIELDS.has(k);
                      const isReadOnly = !editing || lockedField;
                      return (
                        <div
                          key={k}
                          className="grid grid-cols-[132px_minmax(0,1fr)] items-stretch border-b border-line last:border-0 max-[520px]:grid-cols-1"
                        >
                          <span className="flex items-center gap-1.5 bg-[var(--jh-sidebar)]/45 px-3 py-2 font-mono text-[10px] text-tx3">
                            <span className="truncate">{k}</span>
                            {lockedField && editing && (
                              <span className="text-[9px] text-tx3/80">({tr("只读")})</span>
                            )}
                          </span>
                          <Input
                            value={v}
                            readOnly={isReadOnly}
                            onChange={(e) => {
                              if (!lockedField) updateDraftField(k, e.target.value);
                            }}
                            aria-label={k}
                            className={cn(
                              "h-full min-h-[34px] rounded-none px-3 py-2 font-mono text-[10.5px] shadow-none",
                              isReadOnly
                                ? "border-0 bg-transparent text-tx2 hover:border-transparent focus:border-transparent focus:shadow-none"
                                : "border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)]/70 text-tx focus:border-[var(--jh-brand-line)] focus:ring-1 focus:ring-inset focus:ring-[var(--jh-brand-line)]"
                            )}
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}

              {(isDirty || autoMergedFields.length > 0) && (
                <div className="mb-2 flex flex-col gap-2 rounded-md border border-amber/35 bg-amber/10 px-3 py-2 text-[11px] text-amber">
                  <div className="flex flex-wrap items-center gap-2">
                    <AlertTriangle size={13} strokeWidth={1.7} className="flex-none" />
                    <span className="min-w-0 flex-1">
                      {unresolvedConflicts.length > 0
                        ? tr("检测到 {0} 个同字段冲突，请逐项选择保留「服务端最新」或「本地草稿」后再保存。", unresolvedConflicts.length)
                        : autoMergedFields.length > 0
                        ? tr(
                            "已自动合并其他窗口更新的字段（{0}），当前保留你的本地修改；核对无误后点击「保存载荷」。",
                            autoMergedFields.map((f) => f.key).join(", ")
                          )
                        : tr("当前有未保存的编辑修改，批准前请先保存载荷或放弃修改，以免预览与实际归档内容不一致。")}
                    </span>
                    <Button
                      size="sm"
                      onClick={() => setShowDiffById((prev) => ({ ...prev, [selected.id]: !prev[selected.id] }))}
                      disabled={busy}
                    >
                      {showDiff ? tr("收起对比") : tr("对比服务端最新")}
                    </Button>
                    <Button size="sm" onClick={cancelEdit} disabled={busy}>
                      {tr("放弃修改")}
                    </Button>
                    <Button
                      size="sm"
                      variant="primary"
                      onClick={savePayload}
                      disabled={busy || unresolvedConflicts.length > 0}
                      title={unresolvedConflicts.length > 0 ? tr("请先解决同字段冲突后再保存") : undefined}
                    >
                      {tr("保存载荷")}
                    </Button>
                  </div>
                  {(showDiff || unresolvedConflicts.length > 0) &&
                    (conflictFields.length > 0 || autoMergedFields.length > 0 || changedFields.length > 0) && (
                      <div className="flex flex-col gap-2 rounded border border-amber/25 bg-bg/85 p-2 text-[10.5px] text-tx">
                        {conflictFields.map(({ key, baseVal, serverVal, localVal, resolution }) => (
                          <div key={`conflict-${key}`} className="grid grid-cols-1 gap-1.5 rounded border border-danger/35 bg-danger/5 p-2">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="font-mono text-[9.5px] font-semibold text-danger">{key}</span>
                              <Pill tone={resolution ? "ok" : "err"}>
                                {resolution === "server"
                                  ? tr("已选：服务端最新")
                                  : resolution === "local"
                                  ? tr("已选：本地草稿")
                                  : tr("同字段冲突 · 待选择")}
                              </Pill>
                              <span className="flex-1" />
                              <Button
                                size="sm"
                                variant={resolution === "server" ? "primary" : "ghost"}
                                onClick={() => resolveFieldConflict(key, "server")}
                                disabled={busy}
                              >
                                {tr("采用服务端最新")}
                              </Button>
                              <Button
                                size="sm"
                                variant={resolution === "local" ? "primary" : "ghost"}
                                onClick={() => resolveFieldConflict(key, "local")}
                                disabled={busy}
                              >
                                {tr("保留本地修改")}
                              </Button>
                            </div>
                            <div className="grid grid-cols-3 gap-2 max-[980px]:grid-cols-1">
                              <div className="rounded border border-line bg-bg/70 p-1.5">
                                <div className="mb-0.5 text-[9.5px] text-tx3">{tr("原始版本")}</div>
                                <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx3">
                                  {baseVal || tr("（空）")}
                                </pre>
                              </div>
                              <div className="rounded border border-line bg-panel2/60 p-1.5">
                                <div className="mb-0.5 text-[9.5px] text-tx2">{tr("服务端最新")}</div>
                                <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx">
                                  {serverVal || tr("（空）")}
                                </pre>
                              </div>
                              <div className="rounded border border-amber/35 bg-amber/5 p-1.5">
                                <div className="mb-0.5 text-[9.5px] text-amber">{tr("本地草稿")}</div>
                                <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx">
                                  {localVal || tr("（空）")}
                                </pre>
                              </div>
                            </div>
                          </div>
                        ))}
                        {autoMergedFields.map(({ key, baseVal, serverVal }) => (
                          <div key={`merged-${key}`} className="grid grid-cols-1 gap-1 border-b border-line/60 pb-1.5 last:border-b-0 last:pb-0">
                            <div className="flex items-center gap-1.5">
                              <span className="font-mono text-[9.5px] font-semibold text-tx3">{key}</span>
                              <Pill tone="ok">{tr("已自动合并服务端更新")}</Pill>
                            </div>
                            <div className="grid grid-cols-2 gap-2 max-[720px]:grid-cols-1">
                              <div className="rounded border border-line bg-bg/60 p-1.5">
                                <div className="mb-0.5 text-[9.5px] text-tx3">{tr("原始版本")}</div>
                                <pre className="max-h-20 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx3">
                                  {baseVal || tr("（空）")}
                                </pre>
                              </div>
                              <div className="rounded border border-teal/30 bg-teal/5 p-1.5">
                                <div className="mb-0.5 text-[9.5px] text-teal">{tr("服务端最新（已保留）")}</div>
                                <pre className="max-h-20 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx">
                                  {serverVal || tr("（空）")}
                                </pre>
                              </div>
                            </div>
                          </div>
                        ))}
                        {changedFields
                          .filter((f) => !conflictFields.some((c) => c.key === f.key))
                          .map(({ key, serverVal, draftVal }) => (
                            <div key={`local-${key}`} className="grid grid-cols-1 gap-1 border-b border-line/60 pb-1.5 last:border-b-0 last:pb-0">
                              <span className="font-mono text-[9.5px] font-semibold text-tx3">{key}</span>
                              <div className="grid grid-cols-2 gap-2 max-[720px]:grid-cols-1">
                                <div className="rounded border border-line bg-panel2/50 p-1.5">
                                  <div className="mb-0.5 text-[9.5px] text-tx3">{tr("服务端最新")}</div>
                                  <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx2">
                                    {serverVal || tr("（空）")}
                                  </pre>
                                </div>
                                <div className="rounded border border-amber/30 bg-amber/5 p-1.5">
                                  <div className="mb-0.5 text-[9.5px] text-amber">{tr("本地草稿")}</div>
                                  <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-tx">
                                    {draftVal || tr("（空）")}
                                  </pre>
                                </div>
                              </div>
                            </div>
                          ))}
                      </div>
                    )}
                </div>
              )}

              {conflict && (
                <div className="mb-2 flex flex-wrap items-center gap-2 rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
                  <AlertTriangle size={13} strokeWidth={1.7} className="flex-none" />
                  <span className="min-w-0 flex-1">
                    {conflict}
                    {isDirty ? tr("（已保留你当前的编辑草稿，可先复制或点击刷新重新核对）") : ""}
                  </span>
                  <Button size="sm" onClick={reloadLatestProposal} disabled={busy}>
                    {tr("刷新最新提案")}
                  </Button>
                </div>
              )}

              <div className="mb-3 border-t border-line pt-3">
                <Input
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  aria-label={tr("审核备注（驳回时必填）")}
                  placeholder={tr("审核备注（驳回必填）…")}
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="hidden items-center gap-1.5 text-[10px] text-tx3 md:inline-flex">
                  <kbd className="rounded border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1 py-0.5 font-mono text-[9px] text-tx2">J</kbd>
                  <kbd className="rounded border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1 py-0.5 font-mono text-[9px] text-tx2">K</kbd>
                  <span>{bilingual("切换提案", "Navigate")}</span>
                </span>
                <div className="ml-auto flex items-center gap-2">
                  <Button
                    size="sm"
                    onClick={reject}
                    disabled={busy || !note.trim()}
                    className="border-[var(--jh-rose-line)] text-[color:var(--jh-rose)] hover:border-[var(--jh-rose-line)] hover:bg-[var(--jh-rose-soft)] hover:text-[color:var(--jh-rose)] disabled:border-line-strong disabled:text-tx3 disabled:opacity-65"
                  >
                    <X size={13} strokeWidth={1.7} />
                    <span>{tr("驳回")}</span>
                    <kbd className="hidden rounded border border-current/25 px-1 font-mono text-[9px] opacity-75 md:inline">R</kbd>
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={approve}
                    disabled={busy || isDirty}
                    title={isDirty ? tr("请先保存载荷或放弃未保存修改后再批准") : undefined}
                    className="border-transparent bg-[var(--jh-emerald)] font-semibold text-[color:var(--jh-emerald-fg)] shadow-[var(--jh-btn-shadow)] hover:border-transparent hover:bg-[var(--jh-emerald)] hover:text-[color:var(--jh-emerald-fg)] hover:brightness-105 active:bg-[var(--jh-emerald)]"
                  >
                    <Check size={13} strokeWidth={1.7} />
                    <span>{tr("批准写入")}</span>
                    <kbd className="hidden rounded bg-black/15 px-1 font-mono text-[9px] opacity-80 md:inline">A</kbd>
                  </Button>
                </div>
              </div>

              <div className="mt-2.5 flex items-start gap-2 rounded-md border border-line px-2.5 py-2 text-[9.5px] leading-relaxed text-tx3">
                <ShieldCheck size={12} strokeWidth={1.7} className="mt-px flex-none" />
                <span>
                  {tr("批准时服务端会再次校验内容哈希；若返回 409，说明提案在核对期间被修改，需刷新后重新确认。凭据写入保险库，文档归档到文档管理，源码存入源码管理。"
                  )}
                </span>
              </div>
            </div>
          )}
        </div>
      </div>

      <Dialog
        open={previewModalOpen && selected?.kind === "document"}
        onClose={() => setPreviewModalOpen(false)}
        title={payloadDraft.title || selected?.title || tr("文档预览")}
        description={`${tr("站点")} ${payloadDraft.site || selected?.site || tr("未标站点")}${
          (payloadDraft.summary ?? selected?.summary) ? ` · ${payloadDraft.summary ?? selected?.summary}` : ""
        }`}
        width={900}
        footer={
          <Button size="sm" onClick={() => setPreviewModalOpen(false)}>
            {getLocale() === "en" ? "Close" : "关闭"}
          </Button>
        }
      >
        {isDirty && (
          <div className="mt-2 flex items-center gap-2 rounded-md border border-amber/35 bg-amber/10 px-3 py-1.5 text-[11px] text-amber">
            <AlertTriangle size={13} strokeWidth={1.7} className="flex-none" />
            <span>{tr("当前有未保存的编辑修改，批准前请先保存载荷或放弃修改，以免预览与实际归档内容不一致。")}</span>
          </div>
        )}
        <div className="mt-2 rounded-[8px] border border-line bg-bg/70 px-3 py-4 text-[12.5px] leading-[1.75] text-tx sm:px-5">
          <DocMarkdown text={(payloadDraft.body_md ?? String(selected?.payload?.body_md ?? "")) || tr("_（正文为空）_")} />
        </div>
      </Dialog>

      <Dialog
        open={batchApproveOpen}
        onClose={() => !batchBusy && setBatchApproveOpen(false)}
        title={tr("确认批量批准 {0} 条提案？", checkedVisibleItems.length)}
        description={
          checkedCredentialCount > 0
            ? tr("所选包含 {0} 条凭据提案，批准后会直接写入保险库/文档/源码库，请确认均已核对。", checkedCredentialCount)
            : tr("批准后所选提案会直接写入对应知识库或源码库，请确认均已核对。")
        }
        footer={
          <>
            <Button size="sm" disabled={batchBusy} onClick={() => setBatchApproveOpen(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="amber" disabled={batchBusy} onClick={() => void runBatchApprove()}>
              {batchBusy ? tr("处理中…") : tr("确认批量批准")}
            </Button>
          </>
        }
      />

      <Dialog
        open={batchRejectOpen}
        onClose={() => !batchBusy && setBatchRejectOpen(false)}
        title={tr("批量驳回 {0} 条提案", checkedVisibleItems.length)}
        description={tr("请填写统一驳回原因，所选提案会被标记为已驳回且不会落库。")}
        footer={
          <>
            <Button size="sm" disabled={batchBusy} onClick={() => setBatchRejectOpen(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="danger" disabled={batchBusy || !batchRejectNote.trim()} onClick={() => void runBatchReject()}>
              {batchBusy ? tr("处理中…") : tr("确认批量驳回")}
            </Button>
          </>
        }
      >
        <Input
          autoFocus
          value={batchRejectNote}
          onChange={(e) => setBatchRejectNote(e.target.value)}
          placeholder={tr("输入驳回原因（必填）…")}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Enter" && batchRejectNote.trim()) {
              e.preventDefault();
              void runBatchReject();
            }
          }}
          className="mt-2"
        />
      </Dialog>

      <Dialog
        open={askingSecret}
        onClose={() => setAskingSecret(false)}
        title={
          selected?.kind === "credential" && String(selected.payload?.kind || "") === "bank_card"
            ? tr("显示这张银行卡的完整卡号与 CVV？")
            : tr("显示这份提案的密钥值？")
        }
        description={
          selected?.kind === "credential" && String(selected.payload?.kind || "") === "bank_card"
            ? tr("完整卡号与 CVV 将显示 8 秒并自动隐藏，本次操作会写入审计日志。请确认当前环境无旁观者或录屏。")
            : tr("明文会显示 8 秒并自动隐藏，本次操作会写入审计日志。请确认当前环境无旁观者或录屏。")
        }
        footer={
          <>
            <Button size="sm" onClick={() => setAskingSecret(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="amber" onClick={reveal}>
              {tr("确认显示")}
            </Button>
          </>
        }
      />
    </div>
  );
}

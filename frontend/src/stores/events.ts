import { tr } from "@/i18n";
import { create } from "zustand";
import type {
  BudgetLimits,
  ChatAttachment,
  ChatReference,
  HitlKind,
  HitlOption,
  HitlResumePayload,
  HitlSpec,
  Prompt,
  RunStatus,
  StopReasonCode,
  StopReasonInfo,
  TaskValidationCheck,
  TaskValidationReport,
  ToolCall,
  ToolPlanBatch,
  ToolPlanEdge,
  Turn,
  TurnStep,
  WorkflowPlan,
  WorkflowPlanStep,
  WorkflowPlanStepStatus,
  WorkflowStallInfo,
} from "@/lib/types";
import { ApiError, post } from "@/lib/api";
import { toast } from "./toast";
import { useRuns } from "./runs";
import { isToolResultFailure } from "@/chat/toolMeta";
import { VAULT_KINDS } from "@/vault/vaultMeta";

export interface TaskCheckpoint {
  label: string;
  completed: string[];
  nextAction: string;
  acceptanceCriteria: string[];
  savedAt: number;
}

export interface PlanRound {
  index: number;
  goal: string;
  startedAt: number;
  endedAt: number;
  status: RunStatus;
  toolCount: number;
  checkpoints: TaskCheckpoint[];
}

export interface RawRunToolSummary {
  has_doc_archived?: boolean;
  has_source_proposed?: boolean;
  has_cred_proposed?: boolean;
  used_browser?: boolean;
  used_rea?: boolean;
  used_protocol?: boolean;
  ran_python?: boolean;
  used_mail?: boolean;
  wrote_workspace?: boolean;
}

export interface RunToolSummary {
  hasDocArchived: boolean;
  hasSourceProposed: boolean;
  hasCredProposed: boolean;
  usedBrowser: boolean;
  usedRea: boolean;
  usedProtocol: boolean;
  ranPython: boolean;
  usedMail: boolean;
  wroteWorkspace: boolean;
}

export interface RawHistoryWindow {
  mode?: "tail" | "before" | "full";
  msg_start?: number;
  msg_end?: number;
  total_messages?: number;
  round_start?: number;
  round_end?: number;
  total_rounds?: number;
  has_more?: boolean;
  remaining_rounds?: number;
  total_tool_calls?: number;
  tool_summary?: RawRunToolSummary;
}

export interface HistoryWindow {
  msgStart: number;
  msgEnd: number;
  totalMessages: number;
  roundStart: number;
  roundEnd: number;
  totalRounds: number;
  hasMore: boolean;
  remainingRounds: number;
  totalToolCalls: number;
  toolSummary?: RunToolSummary;
}

function normalizeToolSummary(raw: RawRunToolSummary | undefined): RunToolSummary | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  return {
    hasDocArchived: Boolean(raw.has_doc_archived),
    hasSourceProposed: Boolean(raw.has_source_proposed),
    hasCredProposed: Boolean(raw.has_cred_proposed),
    usedBrowser: Boolean(raw.used_browser),
    usedRea: Boolean(raw.used_rea),
    usedProtocol: Boolean(raw.used_protocol),
    ranPython: Boolean(raw.ran_python),
    usedMail: Boolean(raw.used_mail),
    wroteWorkspace: Boolean(raw.wrote_workspace),
  };
}

function normalizeHistoryWindow(
  raw: RawHistoryWindow | undefined,
  msgCount: number,
  roundCount: number,
  toolCount: number
): HistoryWindow {
  if (!raw || typeof raw !== "object") {
    return {
      msgStart: 0,
      msgEnd: msgCount,
      totalMessages: msgCount,
      roundStart: 0,
      roundEnd: roundCount,
      totalRounds: roundCount,
      hasMore: false,
      remainingRounds: 0,
      totalToolCalls: toolCount,
    };
  }
  const msgStart = Math.max(0, Number(raw.msg_start ?? 0) || 0);
  const msgEnd = Math.max(msgStart, Number(raw.msg_end ?? msgStart + msgCount) || 0);
  const totalMessages = Math.max(msgEnd, Number(raw.total_messages ?? msgEnd) || 0);
  const roundStart = Math.max(0, Number(raw.round_start ?? 0) || 0);
  const roundEnd = Math.max(roundStart, Number(raw.round_end ?? roundStart + roundCount) || 0);
  const totalRounds = Math.max(roundEnd, Number(raw.total_rounds ?? roundEnd) || 0);
  const hasMore = Boolean(raw.has_more) && msgStart > 0;
  const remainingRounds = hasMore ? Math.max(1, Number(raw.remaining_rounds ?? roundStart) || roundStart) : 0;
  const totalToolCalls = Math.max(toolCount, Number(raw.total_tool_calls ?? 0) || 0);
  const toolSummary = normalizeToolSummary(raw.tool_summary);
  return {
    msgStart,
    msgEnd,
    totalMessages,
    roundStart,
    roundEnd,
    totalRounds,
    hasMore,
    remainingRounds,
    totalToolCalls,
    ...(toolSummary ? { toolSummary } : {}),
  };
}

function appendCheckpoint(list: TaskCheckpoint[], next: TaskCheckpoint): TaskCheckpoint[] {
  const idx = list.findIndex((item) =>
    (next.savedAt > 0 && item.savedAt === next.savedAt)
    || (item.label === next.label && item.nextAction === next.nextAction && item.completed.length === next.completed.length)
  );
  if (idx >= 0) {
    const copy = list.slice();
    copy[idx] = next;
    return copy;
  }
  return [...list, next];
}

function readCheckpoint(value: unknown): TaskCheckpoint | null {
  if (!value || typeof value !== "object") return null;
  const checkpoint = value as Record<string, unknown>;
  const text = (entry: unknown) => typeof entry === "string" ? entry.trim() : "";
  const items = (entries: unknown) => Array.isArray(entries) ? entries.map(text).filter(Boolean) : [];
  const label = text(checkpoint.label);
  const completed = items(checkpoint.completed);
  const nextAction = text(checkpoint.next_action);
  const acceptanceCriteria = items(checkpoint.acceptance_criteria);
  if (!label && !completed.length && !nextAction && !acceptanceCriteria.length) return null;
  return { label, completed, nextAction, acceptanceCriteria, savedAt: Number(checkpoint.saved_at) || 0 };
}

const VALID_PLAN_STEP_STATUSES = new Set<WorkflowPlanStepStatus>([
  "pending",
  "in_progress",
  "completed",
  "blocked",
  "skipped",
]);

function readWorkflowPlan(value: unknown): WorkflowPlan | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const rawSteps = Array.isArray(raw.steps) ? raw.steps : [];
  const steps: WorkflowPlanStep[] = [];
  for (let i = 0; i < rawSteps.length; i += 1) {
    const item = rawSteps[i];
    if (!item || typeof item !== "object") continue;
    const s = item as Record<string, unknown>;
    const title = typeof s.title === "string" ? s.title.trim() : "";
    if (!title) continue;
    const id = typeof s.id === "string" && s.id.trim() ? s.id.trim() : `s${i + 1}`;
    const rawSt = typeof s.status === "string" ? s.status.trim().toLowerCase() : "pending";
    const status: WorkflowPlanStepStatus = VALID_PLAN_STEP_STATUSES.has(rawSt as WorkflowPlanStepStatus)
      ? (rawSt as WorkflowPlanStepStatus)
      : "pending";
    const rawDeps = Array.isArray(s.depends_on)
      ? s.depends_on
      : Array.isArray(s.dependsOn)
        ? s.dependsOn
        : [];
    const dependsOn = rawDeps
      .map((d) => (typeof d === "string" ? d.trim() : ""))
      .filter(Boolean);
    const note = typeof s.note === "string" ? s.note.trim() : "";
    const updatedAt = Number(s.updated_at ?? s.updatedAt ?? 0) || 0;
    steps.push({ id, title, status, dependsOn, note, updatedAt });
  }
  if (!steps.length) return null;
  const goal = typeof raw.goal === "string" ? raw.goal.trim() : "";
  const revision = Math.max(1, Number(raw.revision ?? 1) || 1);
  const source = raw.source === "auto" ? "auto" : "explicit";
  const updatedAt = Number(raw.updated_at ?? raw.updatedAt ?? 0) || 0;
  return { goal, revision, source, steps, updatedAt };
}

function readToolPlanBatch(ev: Record<string, unknown>): ToolPlanBatch | null {
  const rawEdges = Array.isArray(ev.edges) ? ev.edges : [];
  if (!rawEdges.length) return null;
  const edges: ToolPlanEdge[] = [];
  for (const item of rawEdges) {
    if (!item || typeof item !== "object") continue;
    const e = item as Record<string, unknown>;
    const id = String(e.id ?? "").trim();
    const tool = String(e.tool ?? "").trim();
    if (!id || !tool) continue;
    const strList = (v: unknown) =>
      Array.isArray(v) ? v.map((x) => String(x ?? "").trim()).filter(Boolean) : [];
    edges.push({
      id,
      tool,
      dependsOn: strList(e.depends_on ?? e.dependsOn),
      orderedAfter: strList(e.ordered_after ?? e.orderedAfter),
      policy: String(e.policy ?? "all_succeeded"),
      resources: strList(e.resources),
      wave: Math.max(0, Number(e.wave ?? 0) || 0),
    });
  }
  if (!edges.length) return null;
  return {
    step: Number(ev.step ?? 0) || 0,
    ts: Number(ev.ts ?? 0) || 0,
    edges,
  };
}

function isFresherWorkflowPlan(candidate: WorkflowPlan, current: WorkflowPlan | null): boolean {
  if (!current) return true;
  if (candidate.revision !== current.revision) return candidate.revision > current.revision;
  return candidate.updatedAt > current.updatedAt;
}

const MAX_TOOL_PLAN_BATCHES = 80;

function appendToolPlanBatch(list: ToolPlanBatch[], next: ToolPlanBatch): ToolPlanBatch[] {
  const nextIds = next.edges.map((e) => e.id).join(",");
  const idx = list.findIndex((item) => item.step === next.step && item.edges.map((e) => e.id).join(",") === nextIds);
  if (idx >= 0) {
    const existing = list[idx];
    if (existing.ts === next.ts || (existing.ts > 0 && next.ts > 0 && Math.abs(existing.ts - next.ts) < 0.001)) {
      const copy = list.slice();
      copy[idx] = next;
      return copy;
    }
    if (next.ts > existing.ts) {
      const merged = [...list.slice(0, idx), ...list.slice(idx + 1), next];
      return merged.length > MAX_TOOL_PLAN_BATCHES ? merged.slice(-MAX_TOOL_PLAN_BATCHES) : merged;
    }
    return list;
  }
  const merged = [...list, next];
  return merged.length > MAX_TOOL_PLAN_BATCHES ? merged.slice(-MAX_TOOL_PLAN_BATCHES) : merged;
}

function readValidationReport(value: unknown, ts = 0): TaskValidationReport | null {
  if (!value || typeof value !== "object") return null;
  const r = value as Record<string, unknown>;
  const rawChecks = Array.isArray(r.checks) ? r.checks : [];
  const checks: TaskValidationCheck[] = [];
  for (const item of rawChecks) {
    if (!item || typeof item !== "object") continue;
    const c = item as Record<string, unknown>;
    checks.push({
      name: String(c.name ?? "").trim(),
      passed: Boolean(c.passed),
      required: c.required !== false,
      evidence: String(c.evidence ?? "").trim(),
      evidenceToolCallId: String(c.evidence_tool_call_id ?? c.evidenceToolCallId ?? "").trim(),
      ...(c.issue ? { issue: String(c.issue).trim() } : {}),
    });
  }
  const goal = String(r.goal ?? "").trim();
  const issue = r.issue ? String(r.issue).trim() : "";
  if (!goal && !checks.length && !issue) return null;
  return {
    goal,
    ok: Boolean(r.ok),
    passed: Number(r.passed ?? checks.filter((c) => c.passed).length) || 0,
    total: Number(r.total ?? checks.length) || checks.length,
    requiredTotal: Number(r.required_total ?? r.requiredTotal ?? checks.filter((c) => c.required).length) || 0,
    requiredFailed:
      Number(r.required_failed ?? r.requiredFailed ?? checks.filter((c) => c.required && !c.passed).length) || 0,
    ...(issue ? { issue } : {}),
    checks,
    ts: ts || undefined,
  };
}

const STALL_BOOKKEEPING_TOOLS = new Set([
  "task_plan",
  "task_checkpoint",
  "task_validate",
  "result_read",
]);

function shouldClearStallOnToolOk(toolName: string, stall: WorkflowStallInfo | null): boolean {
  if (!stall) return false;
  if (!STALL_BOOKKEEPING_TOOLS.has(toolName)) return true;
  return stall.scope === "tool" && stall.tool === toolName;
}

function readWorkflowStall(ev: Record<string, unknown>): WorkflowStallInfo | null {
  const suggestedPivot = String(ev.suggested_pivot ?? ev.suggestedPivot ?? "").trim();
  const tool = String(ev.tool ?? "").trim();
  if (!suggestedPivot && !tool) return null;
  return {
    scope: ev.scope === "global" ? "global" : "tool",
    tool,
    toolStreak: Number(ev.tool_streak ?? ev.toolStreak ?? 0) || 0,
    globalStreak: Number(ev.global_streak ?? ev.globalStreak ?? 0) || 0,
    recentKinds: Array.isArray(ev.recent_kinds)
      ? ev.recent_kinds.map((k) => String(k ?? "").trim()).filter(Boolean)
      : [],
    suggestedPivot,
    step: ev.step != null ? Number(ev.step) : undefined,
    ts: Number(ev.ts ?? 0) || undefined,
  };
}

interface RunUsageState {
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  calls: number;
  last_turn_prompt_tokens: number;
  context_window: number;
  context_window_estimated: boolean;
  estimated_cost_usd: number | null;
  budget_limits?: BudgetLimits;
}

export interface BrowserPreviewState {
  browserId: string;
  url: string;
  title: string;
  action: string;
  ts: number;
  seq: number;
  hasImage: boolean;
  active: boolean;
}

interface RunSlice {
  turns: Turn[];
  pendingSteers: Turn[];
  browserPreviews?: Record<string, BrowserPreviewState>;
  resolvedProposalIds?: Record<string, true>;
  lastBudgetMessage?: string;
  stopReason?: StopReasonInfo | null;
  toolCallsCount: number;
  usage: RunUsageState;
  status: RunStatus;
  startedAt: number;
  endedAt: number;
  pendingProposals: number;
  checkpoint: TaskCheckpoint | null;
  workflowPlan: WorkflowPlan | null;
  planActionBusy: { stepId: string; action: "focus" | "skip" | "retry" } | null;
  toolPlans: ToolPlanBatch[];
  validationReport: TaskValidationReport | null;
  workflowStall: WorkflowStallInfo | null;
  planRounds: PlanRound[];
  activity: "thinking" | "tools";
  resuming?: boolean;
  hydrated?: boolean;
  hydratedUpdatedAt?: number;
  loadingInitial?: boolean;
  loadingOlder?: boolean;
  historyWindow?: HistoryWindow;
}

const emptyUsage = (): RunUsageState => ({
  prompt_tokens: 0,
  completion_tokens: 0,
  cached_tokens: 0,
  calls: 0,
  last_turn_prompt_tokens: 0,
  context_window: 0,
  context_window_estimated: true,
  estimated_cost_usd: null,
});

const emptySlice = (): RunSlice => ({
  turns: [],
  pendingSteers: [],
  browserPreviews: {},
  resolvedProposalIds: {},
  lastBudgetMessage: "",
  stopReason: null,
  toolCallsCount: 0,
  usage: emptyUsage(),
  status: "idle",
  startedAt: 0,
  endedAt: 0,
  pendingProposals: 0,
  checkpoint: null,
  workflowPlan: null,
  planActionBusy: null,
  toolPlans: [],
  validationReport: null,
  workflowStall: null,
  planRounds: [],
  activity: "thinking",
});

interface EventsState {
  byRun: Record<string, RunSlice>;
  ensure: (runId: string) => RunSlice;
  setLoadingInitial: (runId: string, loading: boolean) => void;
  setLoadingOlder: (runId: string, loading: boolean) => void;
  setBrowserPreview: (runId: string, preview: BrowserPreviewState) => void;
  markProposalResolved: (proposalId: string, runId?: string) => void;
  apply: (runId: string, ev: any) => void;
  hydrate: (runId: string, turns: Turn[], status?: RunStatus) => void;
  /**
   * Rebuild the turn/tool timeline from a persisted `events_json` list.
   * Used on reload: without this the conversation shows "0 次调用" and an empty
   * thread even though the run recorded dozens of tool calls, because the live
   * event stream only exists while the tab is open.
   */
  replay: (
    runId: string,
    raw: any[],
    status?: RunStatus,
    usage?: Partial<RunSlice["usage"]>,
    messages?: any[],
    pendingProposals?: Prompt[],
    savedCheckpoint?: unknown,
    historyWindow?: RawHistoryWindow,
    updatedAt?: number,
    savedWorkflowPlan?: unknown
  ) => void;
  prependHistory: (
    runId: string,
    raw: any[],
    messages: any[],
    historyWindow?: RawHistoryWindow,
    opts?: { keepLoading?: boolean }
  ) => void;
  planAction: (
    runId: string,
    stepId: string,
    action: "focus" | "skip" | "retry",
    opts?: { note?: string; continueRun?: boolean; providerId?: string }
  ) => Promise<boolean>;
  resume: (runId: string, noteOrPayload: string | HitlResumePayload) => Promise<boolean>;
  resolveReference: (runId: string, decision: "approve" | "deny", scope: "once" | "session", requestId?: string) => Promise<boolean>;
  reset: (runId: string) => void;
}

const seen = new Map<string, number>();
const terminalStatuses = new Set<RunStatus>(["completed", "validation_failed", "stopped", "error"]);

function keyOf(runId: string, ev: any) {
  return [
    runId,
    ev.kind,
    ev.ts ?? 0,
    ev.msg_id ?? "",
    ev.step ?? "",
    ev.request_id ?? "",
    ev.tool_call_id ?? ev.call_id,
    ev.proposal_id,
    ev.steer_id,
    ev.browser_id ?? "",
    ev.seq ?? "",
    ev.id,
  ].join("|");
}

function nowTs() {
  return Date.now() / 1000;
}

// Older runs appended `[操作员手动引用]` and uploaded-attachment turns append `[用户上传附件]`;
// strip both internal blocks from the visible prompt text while preserving chips/thumbnails.
function stripOperatorNote(text: string) {
  let cut = text.length;
  for (const marker of ["\n\n[操作员手动引用]", "\n\n[用户上传附件]"]) {
    const at = text.indexOf(marker);
    if (at >= 0 && at < cut) cut = at;
  }
  return cut < text.length ? text.slice(0, cut) : text;
}

function normalizeOneChatAttachment(raw: unknown): ChatAttachment | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const id = String(item.id ?? "").trim();
  const name = String(item.name ?? "").trim();
  if (!id || !name) return null;
  const kind = item.kind === "image" ? "image" : "file";
  const rawUrl = String(item.url ?? "").trim() || `/api/agent/uploads/${encodeURIComponent(id)}`;
  const safeUrl =
    rawUrl.startsWith("/api/agent/uploads/") || /^data:image\/(?:png|jpeg|gif|webp);base64,/i.test(rawUrl)
      ? rawUrl
      : `/api/agent/uploads/${encodeURIComponent(id)}`;
  return {
    id,
    kind,
    name,
    mimeType: String(item.mimeType ?? item.mime_type ?? "application/octet-stream"),
    size: Number(item.size ?? 0) || 0,
    ...(item.sandboxPath || item.sandbox_path
      ? { sandboxPath: String(item.sandboxPath ?? item.sandbox_path) }
      : {}),
    url: safeUrl,
    ...(kind === "image" && item.width ? { width: Number(item.width) || 0 } : {}),
    ...(kind === "image" && item.height ? { height: Number(item.height) || 0 } : {}),
    ...(item.isText !== undefined || item.is_text !== undefined
      ? { isText: Boolean(item.isText ?? item.is_text) }
      : {}),
  };
}

function mergeChatAttachments(
  existing: ChatAttachment[] | undefined,
  incoming: ChatAttachment[],
): ChatAttachment[] {
  const out = existing ? [...existing] : [];
  const seen = new Set(out.map((item) => item.id));
  for (const item of incoming) {
    if (!seen.has(item.id)) {
      seen.add(item.id);
      out.push(item);
    }
  }
  return out;
}

function normalizeChatAttachments(raw: unknown): ChatAttachment[] {
  if (!Array.isArray(raw)) return [];
  return mergeChatAttachments(
    undefined,
    raw.map(normalizeOneChatAttachment).filter((x): x is ChatAttachment => x !== null),
  );
}

const VALID_STOP_CODES = new Set<StopReasonCode>([
  "user_stopped",
  "budget_exceeded",
  "max_steps",
  "max_tokens_truncated",
  "empty_turn",
  "server_restarted",
  "runtime_error",
  "validation_failed",
  "unknown",
]);

function normalizeStopCode(raw: unknown): StopReasonCode | undefined {
  if (typeof raw !== "string") return undefined;
  const clean = raw.trim().toLowerCase() as StopReasonCode;
  return VALID_STOP_CODES.has(clean) ? clean : undefined;
}

function defaultStopReasonForStatus(status: RunStatus): StopReasonInfo | null {
  if (status === "stopped") {
    return {
      code: "user_stopped",
      message: tr("任务已停止。"),
      hint: tr("可输入「继续」从当前进度恢复执行。"),
    };
  }
  if (status === "error") {
    return {
      code: "runtime_error",
      message: tr("任务在执行过程中发生异常并中断。"),
      hint: tr("可检查上方工具步骤或模型配置后，输入「继续」重试。"),
    };
  }
  if (status === "validation_failed") {
    return {
      code: "validation_failed",
      message: tr("验收未通过，请核对结果（或输入「继续」补全校验）。"),
    };
  }
  return null;
}

function mergeStopReason(
  prev: StopReasonInfo | null,
  ev: Record<string, unknown>,
  fallbackCode: StopReasonCode,
  fallbackMessage: string,
  fallbackHint?: string,
): StopReasonInfo {
  const code = normalizeStopCode(ev.stop_code) ?? fallbackCode;
  const message = String(ev.error ?? ev.reason ?? ev.message ?? ev.note ?? "").trim() || fallbackMessage;
  const hint = String(ev.hint ?? "").trim() || (prev && prev.code === code ? prev.hint : undefined) || fallbackHint;
  const errorType = String(ev.error_type ?? "").trim() || (prev && prev.code === code ? prev.errorType : undefined);
  const ts = Number(ev.ts || 0) || prev?.ts || undefined;
  return {
    code,
    message,
    ...(hint ? { hint } : {}),
    ...(errorType ? { errorType } : {}),
    ...(ts ? { ts } : {}),
  };
}

const VALID_HITL_KINDS = new Set<HitlKind>(["choice", "multi_choice", "confirm", "input", "otp", "browser"]);

function normalizeHitlSpec(ev: Record<string, unknown>, fallbackTs = 0): HitlSpec {
  const reason = String(ev.reason || ev.note || tr("需要人工确认"));
  const rawKind = typeof ev.kind === "string" ? ev.kind.trim().toLowerCase() : "";
  const hitlKind =
    typeof ev.hitl_kind === "string" && VALID_HITL_KINDS.has(ev.hitl_kind as HitlKind)
      ? (ev.hitl_kind as HitlKind)
      : VALID_HITL_KINDS.has(rawKind as HitlKind)
        ? (rawKind as HitlKind)
        : undefined;
  const rawOpts = Array.isArray(ev.options) ? ev.options : [];
  const options: HitlOption[] = [];
  for (const opt of rawOpts) {
    if (typeof opt === "string" && opt.trim()) {
      options.push({ value: opt.trim(), label: opt.trim() });
    } else if (opt && typeof opt === "object") {
      const o = opt as Record<string, unknown>;
      const label = String(o.label ?? o.value ?? "").trim();
      const value = String(o.value ?? label).trim();
      if (!value) continue;
      options.push({
        value,
        label: label || value,
        ...(o.description ? { description: String(o.description) } : {}),
        ...(o.recommended ? { recommended: true } : {}),
      });
    }
  }
  const hitlBid = typeof ev.browser_id === "string" && ev.browser_id.trim() ? ev.browser_id.trim() : undefined;
  return {
    reason,
    note: "",
    at: Number(ev.ts || fallbackTs || 0),
    ...(ev.title ? { title: String(ev.title) } : {}),
    ...(hitlKind ? { kind: hitlKind } : {}),
    ...(options.length ? { options } : {}),
    ...(ev.allow_custom !== undefined ? { allowCustom: Boolean(ev.allow_custom) } : {}),
    ...(ev.allow_skip !== undefined ? { allowSkip: Boolean(ev.allow_skip) } : {}),
    ...(ev.show_browser !== undefined ? { showBrowser: Boolean(ev.show_browser) } : {}),
    ...(ev.placeholder ? { placeholder: String(ev.placeholder) } : {}),
    ...(ev.submit_label ? { submitLabel: String(ev.submit_label) } : {}),
    ...(ev.cancel_label ? { cancelLabel: String(ev.cancel_label) } : {}),
    ...(ev.secret ? { secret: true } : {}),
    ...(typeof ev.code_length === "number" ? { codeLength: ev.code_length } : {}),
    ...(hitlBid ? { browserId: hitlBid } : {}),
  };
}

const STEER_PREFIX = "[操作员运行中插话纠偏]";
function stripSteerPrefix(text: string): { text: string; steered: boolean } {
  if (text.startsWith(STEER_PREFIX)) {
    return { text: text.slice(STEER_PREFIX.length).trimStart(), steered: true };
  }
  return { text, steered: false };
}

function maskAccountDisplay(raw: string): string {
  const s = raw.trim();
  if (!s) return "";
  if (s.includes("...") || s.includes("***")) return s;
  if (s.length <= 8) return `${s.slice(0, 2)}***`;
  return `${s.slice(0, 6)}...${s.slice(-4)}`;
}

function normalizeOneChatReference(raw: unknown): ChatReference | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const id = typeof item.id === "string" ? item.id.trim() : "";
  if (!id) return null;
  const rawKind = (
    typeof item.ref_kind === "string"
      ? item.ref_kind
      : typeof item.target_kind === "string"
        ? item.target_kind
        : typeof item.kind === "string" && item.kind !== "reference_used"
          ? item.kind
          : ""
  ).trim().toLowerCase();
  const kind: ChatReference["kind"] =
    rawKind === "vault" || (!rawKind && /^(?:vault_|cred_)/.test(id)) ? "vault" : "document";
  const label = (typeof item.label === "string" ? item.label.trim() : "") || id;
  const site = typeof item.site === "string" ? item.site.trim() : "";
  const entryKind = typeof item.entry_kind === "string"
    ? item.entry_kind.trim()
    : typeof item.entryKind === "string"
      ? item.entryKind.trim()
      : "";
  const accountMasked = typeof item.account_masked === "string"
    ? item.account_masked.trim()
    : typeof item.accountMasked === "string"
      ? item.accountMasked.trim()
      : "";
  const authorization = typeof item.authorization === "string" ? item.authorization.trim() : "";
  return {
    id,
    kind,
    label,
    ...(site ? { site } : {}),
    ...(entryKind ? { entryKind } : {}),
    ...(accountMasked ? { accountMasked } : {}),
    ...(authorization ? { authorization } : {}),
  };
}

function normalizeChatReferences(raw: unknown): ChatReference[] {
  if (!Array.isArray(raw)) return [];
  return mergeChatReferences(undefined, raw.map(normalizeOneChatReference).filter((x): x is ChatReference => x !== null));
}

function parseOperatorReferences(text: string): ChatReference[] {
  const at = text.indexOf("\n\n[操作员手动引用]");
  if (at < 0) return [];
  const block = text.slice(at);
  const refs: ChatReference[] = [];
  for (const line of block.split(/\r?\n/)) {
    const match = /^\s*-\s*(document|vault)\s*:\s*([A-Za-z0-9_-]+)/i.exec(line);
    if (!match) continue;
    const kind = match[1].toLowerCase() === "vault" ? "vault" : "document";
    const id = match[2].trim();
    if (!id) continue;
    refs.push({ id, kind, label: id });
  }
  return mergeChatReferences(undefined, refs);
}

function mergeChatReferences(existing: ChatReference[] | undefined, incoming: ChatReference[]): ChatReference[] {
  if (!incoming.length) return existing ? existing.slice() : [];
  const out: ChatReference[] = existing ? existing.map((item) => ({ ...item })) : [];
  const indexByKey = new Map<string, number>();
  out.forEach((item, idx) => indexByKey.set(`${item.kind}:${item.id}`, idx));
  for (const item of incoming) {
    const key = `${item.kind}:${item.id}`;
    const idx = indexByKey.get(key);
    if (idx === undefined) {
      indexByKey.set(key, out.length);
      out.push({ ...item });
    } else {
      const cur = out[idx];
      out[idx] = {
        ...cur,
        label: cur.label && cur.label !== cur.id ? cur.label : (item.label || cur.label),
        site: cur.site || item.site,
        entryKind: cur.entryKind || item.entryKind,
        accountMasked: cur.accountMasked || item.accountMasked,
        authorization: cur.authorization || item.authorization,
      };
    }
  }
  return out;
}

function extractToolReference(toolName: string, rawResult: string): ChatReference | null {
  if (
    (toolName !== "document_reference" &&
      toolName !== "vault_reference" &&
      toolName !== "vault_totp_code" &&
      toolName !== "vault_card_cvv") ||
    !rawResult
  )
    return null;
  try {
    const parsed = JSON.parse(rawResult);
    if (!parsed || typeof parsed !== "object" || parsed.ok !== true) return null;
    if (toolName === "document_reference") {
      const id = String(parsed.doc_id || "").trim();
      if (!id) return null;
      const site = String(parsed.site || "").trim();
      const label = String(parsed.title || "").trim() || id;
      const authorization = String(parsed.authorization || "").trim();
      return {
        id,
        kind: "document",
        label,
        ...(site ? { site } : {}),
        ...(authorization ? { authorization } : {}),
      };
    }
    const id = String(parsed.entry_id || "").trim();
    if (!id) return null;
    const site = String(parsed.site || "").trim();
    const label = String(parsed.label || "").trim() || site || id;
    const entryKind =
      toolName === "vault_totp_code"
        ? "totp"
        : toolName === "vault_card_cvv"
          ? "bank_card"
          : String(parsed.kind || "").trim();
    const accountMasked = parsed.card_masked
      ? String(parsed.card_masked).trim()
      : parsed.account_masked
        ? String(parsed.account_masked).trim()
        : maskAccountDisplay(String(parsed.account || ""));
    const authorization = String(parsed.authorization || "").trim();
    return {
      id,
      kind: "vault",
      label,
      ...(site ? { site } : {}),
      ...(entryKind ? { entryKind } : {}),
      ...(accountMasked ? { accountMasked } : {}),
      ...(authorization ? { authorization } : {}),
    };
  } catch {
    return null;
  }
}

function lastAssistant(turns: Turn[]) {
  for (let i = turns.length - 1; i >= 0; i -= 1) if (turns[i].role === "assistant") return turns[i];
  return null;
}

function cloneLastAssistant(turns: Turn[]): Turn | null {
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    if (turns[i].role === "assistant") {
      turns[i] = { ...turns[i] };
      return turns[i];
    }
  }
  return null;
}

function currentAssistant(turns: Turn[], ts: number, id?: string) {
  const last = turns[turns.length - 1];
  if (last?.role === "assistant") return last;
  const turn: Turn = {
    id: `a_${id || turns.length}`, role: "assistant", text: "", reasoning: "", tools: [], steps: [], ts,
  };
  turns.push(turn);
  return turn;
}

function cloneStep(step: TurnStep): TurnStep {
  return { ...step, tools: step.tools.slice() };
}

function stopStepsStreaming(turn: Turn, now = nowTs()): TurnStep[] {
  const steps = turn.steps ?? [];
  return steps.map((step) => {
    if (!step.reasoningStreaming && !step.textStreaming) return step;
    const duration =
      step.reasoningStreaming && !step.reasoningDurationMs && step.reasoningStartedAt
        ? Math.max(1, Math.round((now - step.reasoningStartedAt) * 1000))
        : step.reasoningDurationMs;
    return {
      ...step,
      reasoningStreaming: false,
      textStreaming: false,
      reasoningDurationMs: duration,
    };
  });
}

function syncTurnDerived(turn: Turn) {
  const steps = turn.steps ?? [];
  turn.tools = steps.flatMap((step) => step.tools);
  turn.reasoning = steps.map((step) => step.reasoning).filter((part) => part.trim()).join("\n\n");
  const last = steps[steps.length - 1];
  if (last && last.tools.length === 0 && last.text.trim()) {
    turn.text = last.text;
  } else {
    turn.text = steps.map((step) => step.text).filter((part) => part.trim()).join("\n\n");
  }
  if (!turn.ts) {
    const firstTs = steps.find((step) => step.ts > 0)?.ts ?? 0;
    if (firstTs > 0) turn.ts = firstTs;
  }
}

function ensureStepForEvent(
  turn: Turn,
  ev: any,
  opts: { createNew?: boolean; callId?: string } = {}
): { steps: TurnStep[]; index: number } {
  const baseSteps = opts.createNew ? stopStepsStreaming(turn, Number(ev?.ts) || nowTs()) : (turn.steps ?? []).slice();
  const msgId = ev?.msg_id ? String(ev.msg_id) : "";
  const stepNum = ev?.step != null && Number.isFinite(Number(ev.step)) ? Number(ev.step) : undefined;
  const evTs = Number(ev?.ts) || nowTs();

  if (opts.callId) {
    for (let i = baseSteps.length - 1; i >= 0; i -= 1) {
      if (baseSteps[i].tools.some((tool) => tool.callId === opts.callId)) {
        baseSteps[i] = cloneStep(baseSteps[i]);
        return { steps: baseSteps, index: i };
      }
    }
  }

  if (msgId) {
    for (let i = baseSteps.length - 1; i >= 0; i -= 1) {
      if (baseSteps[i].msgId === msgId) {
        baseSteps[i] = cloneStep(baseSteps[i]);
        return { steps: baseSteps, index: i };
      }
    }
  }

  if (!opts.createNew && stepNum !== undefined) {
    for (let i = baseSteps.length - 1; i >= 0; i -= 1) {
      if (baseSteps[i].step === stepNum && (!msgId || !baseSteps[i].msgId || baseSteps[i].msgId === msgId)) {
        baseSteps[i] = cloneStep(baseSteps[i]);
        if (msgId && !baseSteps[i].msgId) baseSteps[i].msgId = msgId;
        return { steps: baseSteps, index: i };
      }
    }
  }

  if (!opts.createNew && !msgId && stepNum === undefined && baseSteps.length > 0) {
    const idx = baseSteps.length - 1;
    baseSteps[idx] = cloneStep(baseSteps[idx]);
    return { steps: baseSteps, index: idx };
  }

  const last = baseSteps[baseSteps.length - 1];
  if (
    opts.createNew &&
    last &&
    !last.reasoning &&
    !last.text &&
    last.tools.length === 0 &&
    (!msgId || !last.msgId || last.msgId === msgId)
  ) {
    const idx = baseSteps.length - 1;
    baseSteps[idx] = { ...cloneStep(last), msgId: msgId || last.msgId, step: stepNum ?? last.step, ts: last.ts || evTs };
    return { steps: baseSteps, index: idx };
  }

  const fresh: TurnStep = {
    id: msgId || `s_${baseSteps.length}_${Math.random().toString(36).slice(2, 6)}`,
    step: stepNum,
    msgId: msgId || undefined,
    reasoning: "",
    text: "",
    tools: [],
    ts: evTs,
  };
  baseSteps.push(fresh);
  return { steps: baseSteps, index: baseSteps.length - 1 };
}

export const useEvents = create<EventsState>((set, get) => ({
  byRun: {},
  ensure: (runId) => get().byRun[runId] ?? emptySlice(),
  setLoadingInitial: (runId, loading) => {
    if (!runId) return;
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      if (Boolean(cur.loadingInitial) === loading) return s;
      return {
        byRun: {
          ...s.byRun,
          [runId]: { ...cur, loadingInitial: loading },
        },
      };
    });
  },
  setLoadingOlder: (runId, loading) => {
    if (!runId) return;
    set((s) => {
      const cur = s.byRun[runId];
      if (!cur || Boolean(cur.loadingOlder) === loading) return s;
      return {
        byRun: {
          ...s.byRun,
          [runId]: { ...cur, loadingOlder: loading },
        },
      };
    });
  },
  setBrowserPreview: (runId, preview) => {
    if (!runId || !preview) return;
    const bid = (preview.browserId || "default").trim() || "default";
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      return {
        byRun: {
          ...s.byRun,
          [runId]: {
            ...cur,
            browserPreviews: { ...(cur.browserPreviews ?? {}), [bid]: { ...preview, browserId: bid } },
          },
        },
      };
    });
  },
  markProposalResolved: (proposalId, runId) => {
    const pid = (proposalId || "").trim();
    if (!pid) return;
    set((s) => {
      let changed = false;
      const nextByRun = { ...s.byRun };
      const targetIds = runId ? [runId] : Object.keys(s.byRun);
      for (const rid of targetIds) {
        const cur = s.byRun[rid];
        if (!cur) continue;
        const alreadyResolved = Boolean(cur.resolvedProposalIds?.[pid]);
        let removedFromTurns = false;
        const nextTurns = cur.turns.map((turn) => {
          if (!turn.proposals?.some((p) => p.proposalId === pid)) return turn;
          removedFromTurns = true;
          const remaining = turn.proposals.filter((p) => p.proposalId !== pid);
          return {
            ...turn,
            proposals: remaining.length ? remaining : undefined,
          };
        });
        const ownsProposal = Boolean(runId && rid === runId) || removedFromTurns;
        if (!ownsProposal || (alreadyResolved && !removedFromTurns)) continue;
        changed = true;
        nextByRun[rid] = {
          ...cur,
          turns: removedFromTurns ? nextTurns : cur.turns,
          resolvedProposalIds: { ...(cur.resolvedProposalIds ?? {}), [pid]: true },
          pendingProposals:
            alreadyResolved || !removedFromTurns
              ? cur.pendingProposals
              : Math.max(0, cur.pendingProposals - 1),
        };
      }
      return changed ? { byRun: nextByRun } : s;
    });
  },
  hydrate: (runId, turns, status) =>
    set((s) => ({
      byRun: {
        ...s.byRun,
        [runId]: { ...(s.byRun[runId] ?? emptySlice()), turns, status: status ?? s.byRun[runId]?.status ?? "idle" },
      },
    })),
  reset: (runId) => {
    dropPendingDeltas(runId);
    set((s) => ({ byRun: { ...s.byRun, [runId]: emptySlice() } }));
  },
  planAction: async (runId, stepId, action, opts) => {
    if (!runId || !stepId) return false;
    if (get().byRun[runId]?.planActionBusy) return false;
    set((state) => {
      const cur = state.byRun[runId] ?? emptySlice();
      return {
        byRun: {
          ...state.byRun,
          [runId]: { ...cur, planActionBusy: { stepId, action } },
        },
      };
    });
    try {
      const res = await post<{
        workflow_plan?: unknown;
        steered?: boolean;
        steer_id?: string;
        steer_content?: string;
        continued?: boolean;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/plan/action`, {
        step_id: stepId,
        action,
        note: opts?.note ?? "",
        continue_run: Boolean(opts?.continueRun),
        provider_id: opts?.providerId ?? "",
      });
      const nextPlan = readWorkflowPlan(res?.workflow_plan);
      if (nextPlan) {
        set((state) => {
          const cur = state.byRun[runId] ?? emptySlice();
          if (!isFresherWorkflowPlan(nextPlan, cur.workflowPlan)) return state;
          return {
            byRun: {
              ...state.byRun,
              [runId]: { ...cur, workflowPlan: nextPlan },
            },
          };
        });
      }
      if (res?.steered && res.steer_id && res.steer_content) {
        const sid = String(res.steer_id);
        const latest = get().byRun[runId];
        const wsSeen = Array.from(seen.keys()).some(
          (k) => k.startsWith(`${runId}|user_steer|`) && k.includes(`|${sid}|`),
        );
        const alreadyPresent = Boolean(
          latest &&
            (latest.pendingSteers.some((item) => item.steerId === sid) ||
              latest.turns.some((item) => item.steerId === sid)),
        );
        if (latest && !terminalStatuses.has(latest.status) && !wsSeen && !alreadyPresent) {
          get().apply(runId, {
            kind: "user_steer",
            steer_id: sid,
            content: res.steer_content,
            queued: true,
          });
        }
      }
      if (res?.continued) {
        void useRuns.getState().load();
        toast(tr("已按选定步骤继续执行"));
      } else if (res?.steered) {
        toast(action === "skip" ? tr("已标记跳过并通知当前任务") : tr("已向当前任务发送步骤调整指令"));
      } else {
        toast(action === "skip" ? tr("已标记跳过该步骤") : tr("已更新计划步骤状态"));
      }
      return true;
    } catch (error) {
      toast(error instanceof Error ? error.message : tr("更新计划步骤失败"), true);
      return false;
    } finally {
      set((state) => {
        const cur = state.byRun[runId];
        if (!cur || !cur.planActionBusy) return state;
        return {
          byRun: {
            ...state.byRun,
            [runId]: { ...cur, planActionBusy: null },
          },
        };
      });
    }
  },
  resume: async (runId, noteOrPayload) => {
    const current = get().byRun[runId];
    if (current?.status !== "waiting_for_human" || current.resuming) return false;
    const handoff = lastAssistant(current.turns)?.hitl;
    const setBusy = (resuming: boolean) => set((state) => ({
      byRun: { ...state.byRun, [runId]: { ...state.byRun[runId], resuming } },
    }));
    const body: HitlResumePayload =
      typeof noteOrPayload === "string" ? { note: noteOrPayload } : { ...noteOrPayload };
    setBusy(true);
    try {
      await post(`/api/agent/runs/${encodeURIComponent(runId)}/resume`, body);
      const latest = get().byRun[runId];
      if (latest.status === "waiting_for_human" && lastAssistant(latest.turns)?.hitl === handoff) {
        get().apply(runId, { kind: "human_resumed", ts: nowTs() });
      }
      toast(tr("已提交人工确认"));
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const clearedTurns = slice.turns.map((turn) => (turn.hitl ? { ...turn, hitl: undefined } : turn));
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                turns: clearedTurns,
                status: slice.status === "waiting_for_human" ? "stopped" : slice.status,
                ...(slice.status === "waiting_for_human"
                  ? {
                      stopReason: {
                        code: "server_restarted" as const,
                        message: tr("当前会话已停止或因服务重启中断，无法恢复上一次人工等待。"),
                        hint: tr("可直接输入「继续」基于最新进度重新执行。"),
                        ts: nowTs(),
                      },
                    }
                  : {}),
              },
            },
          };
        });
      }
      toast(error instanceof Error ? error.message : tr("恢复执行失败"), true);
      return false;
    } finally {
      setBusy(false);
    }
  },
  resolveReference: async (runId, decision, scope, requestId) => {
    const current = get().byRun[runId];
    if (current?.status !== "waiting_for_human" || current.resuming) return false;
    const pending = lastAssistant(current.turns)?.reference;
    const reqId = (requestId ?? pending?.requestId ?? "").trim();
    const setBusy = (resuming: boolean) => set((state) => ({
      byRun: { ...state.byRun, [runId]: { ...state.byRun[runId], resuming } },
    }));
    setBusy(true);
    try {
      await post(`/api/agent/runs/${encodeURIComponent(runId)}/reference-approval`, {
        decision,
        scope,
        request_id: reqId,
      });
      const latest = get().byRun[runId];
      const latestPending = lastAssistant(latest?.turns ?? [])?.reference;
      if (latest?.status === "waiting_for_human" && latestPending && (!reqId || latestPending.requestId === reqId)) {
        get().apply(runId, { kind: "reference_decision", request_id: reqId, decision, scope, ts: nowTs() });
      }
      return true;
    } catch (error) {
      if (error instanceof ApiError && (error.status === 404 || error.status === 409)) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const clearedTurns = slice.turns.map((turn) => {
            if (!turn.reference) return turn;
            if (reqId && turn.reference.requestId && turn.reference.requestId !== reqId) return turn;
            return { ...turn, reference: undefined };
          });
          const stillWaiting = clearedTurns.some((turn) => Boolean(turn.reference || turn.hitl));
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                turns: clearedTurns,
                status:
                  slice.status === "waiting_for_human" && !stillWaiting
                    ? (error.status === 404 ? "stopped" : "running")
                    : slice.status,
                ...(slice.status === "waiting_for_human" && !stillWaiting && error.status === 404
                  ? {
                      stopReason: {
                        code: "server_restarted" as const,
                        message: tr("当前会话已停止或因服务重启中断，无法提交上一次授权请求。"),
                        hint: tr("可直接输入「继续」基于最新进度重新执行。"),
                        ts: nowTs(),
                      },
                    }
                  : {}),
              },
            },
          };
        });
      }
      toast(error instanceof Error ? error.message : tr("授权提交失败"), true);
      return false;
    } finally {
      setBusy(false);
    }
  },
  replay: (runId, raw, status, usage, messages, pendingProposals, savedCheckpoint, rawHistoryWindow, updatedAt, savedWorkflowPlan) => {
    dropPendingDeltas(runId);
    for (const key of seen.keys()) if (key.startsWith(`${runId}|`)) seen.delete(key);
    const list = Array.isArray(raw) ? raw : [];
    const msgOffset = Math.max(0, Number(rawHistoryWindow?.msg_start ?? 0) || 0);
    const roundOffset = Math.max(0, Number(rawHistoryWindow?.round_start ?? 0) || 0);
    let toolCallsCount = 0;
    let handoff: Turn["hitl"];
    let inferred: RunStatus = "idle";
    let checkpoint = readCheckpoint(savedCheckpoint);
    let workflowPlan = readWorkflowPlan(savedWorkflowPlan);
    let toolPlans: ToolPlanBatch[] = [];
    let validationReport: TaskValidationReport | null = null;
    let workflowStall: WorkflowStallInfo | null = null;
    let latestRequestAt = 0;
    let endedAt = 0;
    let reference: Turn["reference"];
    let activity: RunSlice["activity"] = "thinking";
    const eventRounds: PlanRound[] = [];
    const orphan: { toolCount: number; checkpoints: TaskCheckpoint[] } = { toolCount: 0, checkpoints: [] };
    const toolEventsById = new Map<string, {
      callId: string;
      name: string;
      args?: unknown;
      result: string;
      durationMs: number;
      status: ToolCall["status"];
      repeatFailure: boolean;
      step?: number;
      ts: number;
    }>();
    const reasoningMetaByMsgId = new Map<string, { durationMs: number; ts: number; text: string; step?: number }>();
    const userEventTs: number[] = [];
    const userEventRefs: ChatReference[][] = [];
    const roundUsedRefs: ChatReference[][] = [];
    let orphanUsedRefs: ChatReference[] = [];
    let pendingPickedRefs: ChatReference[] = [];
    let lastBudgetMessage = "";
    let stopReason: StopReasonInfo | null = null;
    for (const ev of list) {
      if (!ev || typeof ev !== "object" || !ev.kind) continue;
      seen.set(keyOf(runId, ev), Date.now());
      if (ev.kind === "reference_picked") {
        pendingPickedRefs = mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.targets));
      }
      if (ev.kind === "user_steer") {
        // Consume any `reference_picked` emitted by `steer_run` so it cannot leak onto the next `user_message`.
        pendingPickedRefs = [];
      }
      if (ev.kind === "reference_used") {
        const usedRef = normalizeOneChatReference(ev);
        if (usedRef) {
          if (roundUsedRefs.length > 0) {
            const rIdx = roundUsedRefs.length - 1;
            roundUsedRefs[rIdx] = mergeChatReferences(roundUsedRefs[rIdx], [usedRef]);
          } else {
            orphanUsedRefs = mergeChatReferences(orphanUsedRefs, [usedRef]);
          }
        }
      }
      if (ev.kind === "user_message") {
        lastBudgetMessage = "";
        stopReason = null;
        workflowStall = null;
        validationReport = null;
        const ts = Number(ev.ts) || 0;
        const rawUserText = String(ev.content ?? ev.text ?? "");
        const evRefs = mergeChatReferences(
          mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.references)),
          parseOperatorReferences(rawUserText),
        );
        pendingPickedRefs = [];
        userEventTs.push(ts);
        userEventRefs.push(evRefs);
        roundUsedRefs.push([]);
        const prev = eventRounds[eventRounds.length - 1];
        if (prev && !terminalStatuses.has(prev.status)) {
          prev.status = "completed";
          prev.endedAt ||= ts;
        }
        eventRounds.push({
          index: eventRounds.length + 1,
          goal: stripOperatorNote(rawUserText),
          startedAt: ts,
          endedAt: 0,
          status: "running",
          toolCount: 0,
          checkpoints: [],
        });
        latestRequestAt = ts || latestRequestAt;
        endedAt = 0;
        inferred = "running";
      }
      if (ev.kind === "thinking" || ev.kind === "user_message") activity = "thinking";
      if (ev.kind === "tool_start" || ev.kind === "tool_end") activity = "tools";
      if (ev.kind === "reasoning" && ev.msg_id) {
        reasoningMetaByMsgId.set(String(ev.msg_id), {
          durationMs: Number(ev.duration_ms ?? 0) || 0,
          ts: Number(ev.ts ?? 0) || 0,
          text: String(ev.text ?? ev.content ?? ""),
          step: ev.step != null ? Number(ev.step) : undefined,
        });
      }
      if (ev.kind === "task_checkpoint") {
        const recorded = readCheckpoint(ev.checkpoint);
        if (recorded) {
          if (recorded.savedAt >= (checkpoint?.savedAt ?? 0)) checkpoint = recorded;
          const active = eventRounds[eventRounds.length - 1];
          if (active) active.checkpoints = appendCheckpoint(active.checkpoints, recorded);
          else orphan.checkpoints = appendCheckpoint(orphan.checkpoints, recorded);
        }
      }
      if (ev.kind === "workflow_plan") {
        const parsedPlan = readWorkflowPlan(ev.plan ?? ev.workflow_plan);
        if (parsedPlan && isFresherWorkflowPlan(parsedPlan, workflowPlan)) {
          workflowPlan = parsedPlan;
        }
      }
      if (ev.kind === "tool_plan") {
        const batch = readToolPlanBatch(ev);
        if (batch) toolPlans = appendToolPlanBatch(toolPlans, batch);
      }
      if (ev.kind === "task_validation") {
        const parsedReport = readValidationReport(ev.report, Number(ev.ts ?? 0) || 0);
        if (parsedReport) validationReport = parsedReport;
      }
      if (ev.kind === "workflow_stall") {
        const parsedStall = readWorkflowStall(ev);
        if (parsedStall) workflowStall = parsedStall;
      }
      if (ev.kind === "tool_start") {
        toolCallsCount += 1;
        const active = eventRounds[eventRounds.length - 1];
        if (active) active.toolCount += 1;
        else orphan.toolCount += 1;
        const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
        if (callId) {
          toolEventsById.set(callId, {
            callId,
            name: String(ev.tool ?? ev.name ?? "tool"),
            args: ev.arguments ?? ev.args,
            result: "",
            durationMs: 0,
            status: "running",
            repeatFailure: false,
            step: ev.step != null ? Number(ev.step) : undefined,
            ts: Number(ev.ts ?? 0) || 0,
          });
        }
      }
      if (ev.kind === "tool_end") {
        const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
        const prev = callId ? toolEventsById.get(callId) : undefined;
        const endedTool = String(ev.tool ?? ev.name ?? prev?.name ?? "").trim();
        const rawRes = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
        const toolStatus: ToolCall["status"] = ev.skipped
          ? "skipped"
          : ev.repeat_failure || ev.ok === false || (ev.ok !== true && isToolResultFailure(rawRes, ev.error))
            ? "fail"
            : "ok";
        if (toolStatus === "ok" && shouldClearStallOnToolOk(endedTool, workflowStall)) {
          workflowStall = null;
        }
        if (callId) {
          toolEventsById.set(callId, {
            callId,
            name: endedTool || "tool",
            args: prev?.args,
            result: rawRes,
            durationMs: Number(ev.duration_ms ?? prev?.durationMs ?? 0) || 0,
            status: toolStatus,
            repeatFailure: Boolean(ev.repeat_failure),
            step: ev.step != null ? Number(ev.step) : prev?.step,
            ts: prev?.ts || Number(ev.ts ?? 0) || 0,
          });
        }
      }
      if (ev.kind === "waiting_for_human") {
        inferred = "waiting_for_human";
        reference = undefined;
        handoff = normalizeHitlSpec(ev);
      }
      if (ev.kind === "reference_requested") {
        inferred = "waiting_for_human";
        handoff = undefined;
        const rawDetail = ev.detail && typeof ev.detail === "object" ? ev.detail : undefined;
        reference = {
          requestId: String(ev.request_id || ""),
          tool: String(ev.tool || ""),
          target: String(ev.target || ""),
          label: String(ev.label || ""),
          kind: String(
            ev.target_kind ||
              (ev.tool === "vault_reference" || ev.tool === "vault_totp_code" || ev.tool === "vault_card_cvv"
                ? "vault"
                : "document")
          ),
          ...(rawDetail ? { detail: rawDetail } : {}),
        };
      }
      if (ev.kind === "reference_decision" || ev.kind === "reference_timeout") {
        const reqId = String(ev.request_id || "");
        if (!reqId || !reference?.requestId || reference.requestId === reqId) {
          reference = undefined;
          inferred = "running";
        }
      }
      if (ev.kind === "human_resumed") {
        inferred = "running";
        stopReason = null;
      }
      if (ev.kind === "recovery_interrupted") {
        inferred = "stopped";
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "server_restarted",
          tr("服务重启导致任务中断；未自动重放操作。"),
          tr("继续前请先核对外部实时状态，确认无误后再输入「继续」。"),
        );
      }
      if (ev.kind === "status_change" && ev.status) {
        inferred = ev.status === "error" && String(inferred) === "validation_failed" ? "validation_failed" : ev.status;
        if (inferred === "running" || inferred === "waiting_for_human") {
          stopReason = null;
        } else if (inferred === "completed") {
          stopReason = ev.stop_code === "max_steps"
            ? mergeStopReason(stopReason, ev, "max_steps", tr("已达到本轮最大执行步数上限，任务暂停。"))
            : null;
        } else if (inferred === "stopped" || inferred === "error" || inferred === "validation_failed") {
          const hasExplicit = Boolean(String(ev.reason ?? ev.note ?? "").trim() || ev.stop_code);
          if (hasExplicit) {
            const fallbackCode: StopReasonCode =
              inferred === "error" ? "runtime_error" : inferred === "validation_failed" ? "validation_failed" : "user_stopped";
            stopReason = mergeStopReason(
              stopReason,
              ev,
              fallbackCode,
              defaultStopReasonForStatus(inferred)?.message ?? tr("任务已停止。"),
            );
          } else if (!stopReason) {
            stopReason = defaultStopReasonForStatus(inferred);
          }
        }
      }
      if (ev.kind === "budget_exceeded") {
        inferred = "stopped";
        lastBudgetMessage = String(ev.message || "");
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "budget_exceeded",
          tr("已达到本轮执行预算上限，任务暂停。"),
          tr("可输入「继续」再开启一轮预算，或在会话右上角调高预算上限。"),
        );
      }
      if (ev.kind === "task_completion") {
        inferred = ev.validation === "failed" ? "validation_failed" : (ev.status || "completed");
        if (inferred === "validation_failed") {
          stopReason = mergeStopReason(
            stopReason,
            ev,
            "validation_failed",
            tr("验收未通过，请核对结果（或输入「继续」补全校验）。"),
          );
        } else if (inferred === "completed" && stopReason?.code !== "max_steps") {
          stopReason = null;
        }
      }
      if (ev.kind === "error") {
        inferred = "error";
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "runtime_error",
          tr("任务在执行过程中发生异常并中断。"),
        );
      }
      if (ev.kind === "failure_breaker") inferred = "error";
      const activeRound = eventRounds[eventRounds.length - 1];
      if (activeRound) {
        activeRound.status = inferred;
        if (
          terminalStatuses.has(inferred) &&
          (ev.kind === "status_change" || ev.kind === "task_completion" || ev.kind === "error" || ev.kind === "failure_breaker")
        ) activeRound.endedAt ||= Number(ev.ts) || 0;
      }
      if (
        terminalStatuses.has(inferred) &&
        (ev.kind === "status_change" || ev.kind === "task_completion" || ev.kind === "error")
      ) endedAt ||= Number(ev.ts) || 0;
      if (terminalStatuses.has(inferred)) {
        workflowStall = null;
      }
      if (inferred !== "waiting_for_human") {
        handoff = undefined;
        reference = undefined;
      }
    }
    const runStatus = status === "error" && inferred === "validation_failed" ? "validation_failed" : (status ?? inferred);
    if (runStatus === "running" || runStatus === "waiting_for_human") {
      stopReason = null;
    } else if (runStatus === "completed" && stopReason?.code !== "max_steps") {
      stopReason = null;
    } else if ((runStatus === "stopped" || runStatus === "error" || runStatus === "validation_failed") && !stopReason) {
      stopReason = defaultStopReasonForStatus(runStatus);
    }
    const turns: Turn[] = [];
    const history = Array.isArray(messages) ? messages : [];
    const toolResultById = new Map<string, { content: string; name: string }>();
    for (const message of history) {
      if (message?.role === "tool" && message.tool_call_id) {
        toolResultById.set(String(message.tool_call_id), {
          content: String(message.content ?? ""),
          name: String(message.name ?? ""),
        });
      }
    }
    const seenCallIds = new Set<string>();
    const seenMsgIds = new Set<string>();
    for (let mIdx = 0; mIdx < history.length; mIdx += 1) {
      const message = history[mIdx];
      const absIdx = msgOffset + mIdx;
      const role = message?.role;
      if (role === "user") {
        const rawContent = String(message?.content ?? "");
        const strippedNote = stripOperatorNote(rawContent);
        const { text, steered: prefixSteered } = stripSteerPrefix(strippedNote);
        const steered = Boolean(message?.steered) || prefixSteered;
        const userAtts = normalizeChatAttachments(message?.attachments);
        if ((!text.trim() && userAtts.length === 0) || (!steered && /^\[(?:熔断|恢复信息|系统|内部|提示)/.test(text))) continue;
        const userRefs = mergeChatReferences(
          normalizeChatReferences(message?.references),
          parseOperatorReferences(rawContent),
        );
        turns.push({
          id: `u_m${absIdx}`,
          role: "user",
          text,
          reasoning: "",
          tools: [],
          steps: [],
          ...(steered ? { steered: true } : {}),
          ...(userRefs.length ? { references: userRefs } : {}),
          ...(userAtts.length ? { attachments: userAtts } : {}),
          ts: Number(message?.ts ?? 0),
        });
      } else if (role === "assistant") {
        const text = String(message?.content ?? "");
        const reasoning = String(message?.reasoning ?? message?.reasoning_content ?? "");
        const rawTcs = Array.isArray(message?.tool_calls) ? message.tool_calls : [];
        if (!text.trim() && !reasoning.trim() && rawTcs.length === 0) continue;
        const msgId = message?.msg_id ? String(message.msg_id) : "";
        if (msgId) seenMsgIds.add(msgId);
        const rMeta = msgId ? reasoningMetaByMsgId.get(msgId) : undefined;
        const stepTs = Number(message?.ts ?? rMeta?.ts ?? 0);
        const assistant = currentAssistant(turns, stepTs, `m${absIdx}`);
        const steps = assistant.steps ?? (assistant.steps = []);
        const tools: ToolCall[] = rawTcs.map((tc: any, idx: number) => {
          const callId = String(tc?.id ?? `tc_m${absIdx}_${steps.length}_${idx}`);
          seenCallIds.add(callId);
          const name = String(tc?.name ?? tc?.function?.name ?? "tool");
          let args = tc?.arguments ?? tc?.function?.arguments;
          if (typeof args === "string") {
            try {
              args = JSON.parse(args);
            } catch {
              /* keep raw string */
            }
          }
          const evMeta = toolEventsById.get(callId);
          const msgRes = toolResultById.get(callId);
          const rawResult = evMeta?.result || msgRes?.content || "";
          const usedRef = extractToolReference(name, msgRes?.content || rawResult);
          if (usedRef) {
            assistant.references = mergeChatReferences(assistant.references, [usedRef]);
          }
          const callStatus: ToolCall["status"] = evMeta
            ? evMeta.status
            : msgRes
              ? (isToolResultFailure(rawResult) ? "fail" : "ok")
              : (runStatus === "running" ? "running" : "ok");
          return {
            callId,
            name,
            args: args ?? evMeta?.args,
            result: rawResult ? rawResult.slice(0, 1200) : "",
            status: callStatus,
            startedAt: evMeta?.ts || stepTs || undefined,
            durationMs: evMeta?.durationMs || undefined,
            repeatFailure: evMeta?.repeatFailure,
            step: evMeta?.step ?? (typeof message?.step === "number" ? message.step : undefined),
          };
        });
        const stepObj: TurnStep = {
          id: msgId || `s_m${absIdx}_${steps.length}`,
          step: typeof message?.step === "number" ? message.step : rMeta?.step,
          msgId: msgId || undefined,
          reasoning,
          reasoningDurationMs: Number(message?.reasoning_ms ?? rMeta?.durationMs ?? 0) || undefined,
          text,
          tools,
          ts: stepTs || tools[0]?.startedAt || 0,
        };
        steps.push(stepObj);
        syncTurnDerived(assistant);
      }
    }
    const pending = (pendingProposals ?? []).filter((item) =>
      item.run_id === runId && item.id && (!item.status || item.status === "pending")
    );
    if (pending.length) {
      currentAssistant(turns, 0).proposals = pending.map((item) => ({
        kind:
          item.kind === "credential"
            ? "credential"
            : item.kind === "source_code"
            ? "source_code"
            : "document",
        proposalId: item.id,
        title: item.title || item.site,
        site: item.site,
        ...(item.content_hash ? { contentHash: item.content_hash } : {}),
      }));
    }
    const pendingSteers: Turn[] = [];
    if ((runStatus === "running" || runStatus === "waiting_for_human") && turns.length) {
      const assistant = currentAssistant(turns, 0);
      const steps = assistant.steps ?? (assistant.steps = []);
      let tailStart = 0;
      for (let i = list.length - 1; i >= 0; i -= 1) {
        if (list[i]?.kind === "user_message") {
          tailStart = i + 1;
          break;
        }
      }
      const trailingEvents = list.slice(tailStart);
      const resolvedSteerIds = new Set<string>();
      for (const ev of trailingEvents) {
        if ((ev?.kind === "steer_applied" || ev?.kind === "steer_dropped") && Array.isArray(ev.steer_ids)) {
          for (const sid of ev.steer_ids) resolvedSteerIds.add(String(sid));
        }
      }
      for (const ev of trailingEvents) {
        if (!ev || typeof ev !== "object") continue;
        if (ev.kind === "user_steer") {
          const sid = String(ev.steer_id ?? "");
          if (sid && !resolvedSteerIds.has(sid) && !pendingSteers.some((item) => item.steerId === sid)) {
            const steerRefs = normalizeChatReferences(ev.references);
            const steerAtts = normalizeChatAttachments(ev.attachments);
            pendingSteers.push({
              id: `u_steer_${sid}`,
              role: "user",
              text: stripOperatorNote(String(ev.content ?? ev.text ?? "")),
              reasoning: "",
              tools: [],
              steps: [],
              steered: true,
              steerPending: true,
              steerId: sid,
              ...(steerRefs.length ? { references: steerRefs } : {}),
              ...(steerAtts.length ? { attachments: steerAtts } : {}),
              ts: Number(ev.ts ?? 0),
            });
          }
        }
        if (ev.kind === "reference_used") {
          const usedRef = normalizeOneChatReference(ev);
          if (usedRef) assistant.references = mergeChatReferences(assistant.references, [usedRef]);
        }
        if (ev.kind === "tool_start") {
          const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
          if (!callId || seenCallIds.has(callId)) continue;
          seenCallIds.add(callId);
          const evMeta = toolEventsById.get(callId);
          const stepNum = ev.step != null ? Number(ev.step) : undefined;
          let targetStep = steps.find((s) => stepNum !== undefined && s.step === stepNum);
          if (!targetStep) {
            targetStep = { id: `s_live_${steps.length}`, step: stepNum, reasoning: "", text: "", tools: [], ts: Number(ev.ts ?? 0) };
            steps.push(targetStep);
          }
          targetStep.tools.push({
            callId,
            name: evMeta?.name ?? String(ev.tool ?? ev.name ?? "tool"),
            args: evMeta?.args ?? ev.arguments ?? ev.args,
            result: evMeta?.result ?? "",
            status: evMeta?.status ?? "running",
            startedAt: evMeta?.ts || Number(ev.ts ?? 0) || undefined,
            durationMs: evMeta?.durationMs || undefined,
            repeatFailure: evMeta?.repeatFailure,
            step: stepNum,
          });
          syncTurnDerived(assistant);
        }
      }
      if (runStatus === "running") {
        const lastEv = trailingEvents[trailingEvents.length - 1];
        if (lastEv?.kind === "thinking") {
          const mid = lastEv.msg_id ? String(lastEv.msg_id) : "";
          if (!mid || !seenMsgIds.has(mid)) {
            steps.push({
              id: mid || `s_live_${steps.length}`,
              msgId: mid || undefined,
              step: lastEv.step != null ? Number(lastEv.step) : undefined,
              reasoning: "",
              text: "",
              tools: [],
              ts: Number(lastEv.ts ?? 0),
            });
          }
        }
        assistant.streaming = true;
      }
    }
    if (runStatus === "waiting_for_human" && reference) {
      currentAssistant(turns, 0).reference = reference;
    } else if (runStatus === "waiting_for_human") {
      currentAssistant(turns, handoff?.at ?? 0).hitl = handoff ?? { reason: tr("需要人工确认"), note: "", at: 0 };
    }
    const userTurns = turns.filter((turn) => turn.role === "user" && !turn.steered);
    const roundAssistants: (Turn | null)[] = [];
    let assistCursor = -1;
    for (const turn of turns) {
      if (turn.role === "user" && !turn.steered) {
        assistCursor += 1;
        roundAssistants[assistCursor] = null;
      } else if (turn.role === "assistant" && assistCursor >= 0) {
        roundAssistants[assistCursor] = turn;
      }
    }
    const tsOffset = userTurns.length - userEventTs.length;
    for (let j = 0; j < userEventTs.length; j += 1) {
      const targetIdx = tsOffset + j;
      if (targetIdx >= 0 && targetIdx < userTurns.length) {
        if (!userTurns[targetIdx].ts && userEventTs[j] > 0) {
          userTurns[targetIdx].ts = userEventTs[j];
        }
        if (userEventRefs[j]?.length) {
          userTurns[targetIdx].references = mergeChatReferences(userTurns[targetIdx].references, userEventRefs[j]);
        }
        if (roundUsedRefs[j]?.length) {
          const targetAssistant = roundAssistants[targetIdx];
          if (targetAssistant) {
            targetAssistant.references = mergeChatReferences(targetAssistant.references, roundUsedRefs[j]);
          } else if (targetIdx === userTurns.length - 1) {
            const created = currentAssistant(turns, 0);
            created.references = mergeChatReferences(created.references, roundUsedRefs[j]);
            roundAssistants[targetIdx] = created;
          }
        }
      }
    }
    if (orphanUsedRefs.length > 0) {
      if (roundAssistants.length > 0) {
        const orphanIdx = roundUsedRefs.length > 0 ? Math.max(0, tsOffset - 1) : roundAssistants.length - 1;
        const dstAssistant = roundAssistants[orphanIdx];
        if (dstAssistant) {
          dstAssistant.references = mergeChatReferences(dstAssistant.references, orphanUsedRefs);
        }
      } else {
        const dstAssistant = lastAssistant(turns);
        if (dstAssistant) {
          dstAssistant.references = mergeChatReferences(dstAssistant.references, orphanUsedRefs);
        }
      }
    } else if (userTurns.length === 0 && roundUsedRefs.length > 0) {
      const dstAssistant = lastAssistant(turns);
      if (dstAssistant) {
        const allUsed = roundUsedRefs.reduce<ChatReference[]>((acc, refs) => mergeChatReferences(acc, refs), []);
        if (allUsed.length) dstAssistant.references = mergeChatReferences(dstAssistant.references, allUsed);
      }
    }
    const totalHistoryTools = turns.reduce((sum, turn) => sum + turn.tools.length, 0);
    if (totalHistoryTools > toolCallsCount) toolCallsCount = totalHistoryTools;
    const windowTotalTools = Number(rawHistoryWindow?.total_tool_calls ?? 0) || 0;
    if (windowTotalTools > toolCallsCount) toolCallsCount = windowTotalTools;
    let planRounds: PlanRound[] = [];
    if (userTurns.length > 0) {
      const assistantToolCounts: number[] = [];
      let roundCursor = -1;
      for (const turn of turns) {
        if (turn.role === "user" && !turn.steered) {
          roundCursor += 1;
          assistantToolCounts[roundCursor] = 0;
        } else if (turn.role === "assistant" && roundCursor >= 0) {
          assistantToolCounts[roundCursor] += turn.tools.length;
        }
      }
      planRounds = userTurns.map((turn, idx) => ({
        index: roundOffset + idx + 1,
        goal: turn.text,
        startedAt: turn.ts,
        endedAt: 0,
        status: idx === userTurns.length - 1 ? runStatus : "completed",
        toolCount: assistantToolCounts[idx] ?? 0,
        checkpoints: [],
      }));
      const offset = planRounds.length - eventRounds.length;
      for (let j = 0; j < eventRounds.length; j += 1) {
        const targetIdx = offset + j;
        if (targetIdx < 0 || targetIdx >= planRounds.length) continue;
        const src = eventRounds[j];
        const dst = planRounds[targetIdx];
        dst.startedAt = src.startedAt || dst.startedAt;
        dst.endedAt = src.endedAt;
        dst.toolCount = Math.max(dst.toolCount, src.toolCount);
        dst.checkpoints = src.checkpoints.slice();
        dst.status = targetIdx === planRounds.length - 1
          ? runStatus
          : (terminalStatuses.has(src.status) ? src.status : "completed");
      }
      if (orphan.toolCount > 0 || orphan.checkpoints.length > 0) {
        const orphanIdx = eventRounds.length > 0 ? Math.max(0, offset - 1) : planRounds.length - 1;
        const dst = planRounds[orphanIdx];
        if (dst) {
          dst.toolCount = Math.max(dst.toolCount, orphan.toolCount);
          for (const cp of orphan.checkpoints) dst.checkpoints = appendCheckpoint(dst.checkpoints, cp);
        }
      }
    } else if (eventRounds.length > 0) {
      planRounds = eventRounds.map((round, idx) => ({
        ...round,
        index: roundOffset + idx + 1,
        status: idx === eventRounds.length - 1 ? runStatus : (terminalStatuses.has(round.status) ? round.status : "completed"),
      }));
    }
    const persistedCp = readCheckpoint(savedCheckpoint);
    if (persistedCp && planRounds.length > 0) {
      const firstLoadedStart = planRounds[0].startedAt;
      const belongsToUnloadedEarlierRound =
        Boolean(rawHistoryWindow?.has_more) &&
        persistedCp.savedAt > 0 &&
        firstLoadedStart > 0 &&
        persistedCp.savedAt < firstLoadedStart;
      if (!belongsToUnloadedEarlierRound) {
        let targetIdx = planRounds.length - 1;
        if (persistedCp.savedAt > 0) {
          for (let i = planRounds.length - 1; i >= 0; i -= 1) {
            if (planRounds[i].startedAt > 0 && planRounds[i].startedAt <= persistedCp.savedAt) {
              targetIdx = i;
              break;
            }
          }
        }
        planRounds[targetIdx].checkpoints = appendCheckpoint(planRounds[targetIdx].checkpoints, persistedCp);
      }
    }
    const historyWindow = normalizeHistoryWindow(rawHistoryWindow, history.length, planRounds.length, toolCallsCount);
    set((s) => ({
      byRun: {
        ...s.byRun,
        [runId]: {
          ...(s.byRun[runId] ?? emptySlice()),
          turns,
          pendingSteers,
          lastBudgetMessage,
          stopReason,
          toolCallsCount,
          status: runStatus,
          startedAt: latestRequestAt,
          endedAt: terminalStatuses.has(runStatus) ? endedAt : 0,
          activity,
          checkpoint: checkpoint && checkpoint.savedAt >= latestRequestAt ? checkpoint : null,
          workflowPlan,
          toolPlans,
          validationReport,
          workflowStall: terminalStatuses.has(runStatus) ? null : workflowStall,
          planRounds,
          pendingProposals: pending.length,
          resolvedProposalIds: {},
          hydrated: true,
          hydratedUpdatedAt: Number(updatedAt ?? 0) || 0,
          loadingInitial: false,
          loadingOlder: false,
          historyWindow,
          usage: {
            prompt_tokens: Number(usage?.prompt_tokens ?? 0),
            completion_tokens: Number(usage?.completion_tokens ?? 0),
            cached_tokens: Number(usage?.cached_tokens ?? 0),
            calls: Number(usage?.calls ?? 0),
            last_turn_prompt_tokens: Number(usage?.last_turn_prompt_tokens ?? 0),
            context_window: Number(usage?.context_window ?? 0),
            context_window_estimated: usage?.context_window_estimated !== false,
            estimated_cost_usd:
              typeof usage?.estimated_cost_usd === "number" && Number.isFinite(usage.estimated_cost_usd)
                ? usage.estimated_cost_usd
                : null,
            budget_limits: usage?.budget_limits,
          },
        },
      },
    }));
  },
  prependHistory: (runId, raw, messages, rawHistoryWindow, opts) => {
    const cur = get().byRun[runId];
    if (!cur) return;
    const history = Array.isArray(messages) ? messages : [];
    const list = Array.isArray(raw) ? raw : [];
    const curWin = cur.historyWindow;
    const nextWin = normalizeHistoryWindow(rawHistoryWindow, history.length, 0, cur.toolCallsCount);
    if (curWin && nextWin.msgStart >= curWin.msgStart) {
      set((s) => {
        const latest = s.byRun[runId];
        if (!latest) return s;
        return {
          byRun: {
            ...s.byRun,
            [runId]: {
              ...latest,
              loadingOlder: opts?.keepLoading ? latest.loadingOlder : false,
              historyWindow: latest.historyWindow
                ? { ...latest.historyWindow, hasMore: false, remainingRounds: 0 }
                : undefined,
            },
          },
        };
      });
      return;
    }

    const msgOffset = nextWin.msgStart;
    const roundOffset = nextWin.roundStart;
    const toolEventsById = new Map<string, {
      callId: string;
      name: string;
      args?: unknown;
      result: string;
      durationMs: number;
      status: ToolCall["status"];
      hasEnd: boolean;
      repeatFailure: boolean;
      step?: number;
      ts: number;
    }>();
    const reasoningMetaByMsgId = new Map<string, { durationMs: number; ts: number; text: string; step?: number }>();
    const userEventTs: number[] = [];
    const userEventRefs: ChatReference[][] = [];
    const roundUsedRefs: ChatReference[][] = [];
    const eventRounds: PlanRound[] = [];
    let olderToolPlans: ToolPlanBatch[] = [];
    let pendingPickedRefs: ChatReference[] = [];
    let roundStatus: RunStatus = "completed";

    for (const ev of list) {
      if (!ev || typeof ev !== "object" || !ev.kind) continue;
      if (ev.kind === "reference_picked") {
        pendingPickedRefs = mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.targets));
      }
      if (ev.kind === "user_steer") {
        pendingPickedRefs = [];
      }
      if (ev.kind === "reference_used") {
        const usedRef = normalizeOneChatReference(ev);
        if (usedRef && roundUsedRefs.length > 0) {
          const rIdx = roundUsedRefs.length - 1;
          roundUsedRefs[rIdx] = mergeChatReferences(roundUsedRefs[rIdx], [usedRef]);
        }
      }
      if (ev.kind === "user_message") {
        const ts = Number(ev.ts) || 0;
        const rawUserText = String(ev.content ?? ev.text ?? "");
        const evRefs = mergeChatReferences(
          mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.references)),
          parseOperatorReferences(rawUserText),
        );
        pendingPickedRefs = [];
        userEventTs.push(ts);
        userEventRefs.push(evRefs);
        roundUsedRefs.push([]);
        const prevRound = eventRounds[eventRounds.length - 1];
        if (prevRound && !terminalStatuses.has(prevRound.status)) {
          prevRound.status = "completed";
          prevRound.endedAt ||= ts;
        }
        roundStatus = "running";
        eventRounds.push({
          index: roundOffset + eventRounds.length + 1,
          goal: stripOperatorNote(rawUserText),
          startedAt: ts,
          endedAt: 0,
          status: "running",
          toolCount: 0,
          checkpoints: [],
        });
      }
      if (ev.kind === "reasoning" && ev.msg_id) {
        reasoningMetaByMsgId.set(String(ev.msg_id), {
          durationMs: Number(ev.duration_ms ?? 0) || 0,
          ts: Number(ev.ts ?? 0) || 0,
          text: String(ev.text ?? ev.content ?? ""),
          step: ev.step != null ? Number(ev.step) : undefined,
        });
      }
      if (ev.kind === "task_checkpoint") {
        const recorded = readCheckpoint(ev.checkpoint);
        const activeRound = eventRounds[eventRounds.length - 1];
        if (recorded && activeRound) {
          activeRound.checkpoints = appendCheckpoint(activeRound.checkpoints, recorded);
        }
      }
      if (ev.kind === "tool_plan") {
        const batch = readToolPlanBatch(ev);
        if (batch) olderToolPlans = appendToolPlanBatch(olderToolPlans, batch);
      }
      if (ev.kind === "tool_start") {
        const activeRound = eventRounds[eventRounds.length - 1];
        if (activeRound) activeRound.toolCount += 1;
        const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
        if (callId) {
          toolEventsById.set(callId, {
            callId,
            name: String(ev.tool ?? ev.name ?? "tool"),
            args: ev.arguments ?? ev.args,
            result: "",
            durationMs: 0,
            status: "ok",
            hasEnd: false,
            repeatFailure: false,
            step: ev.step != null ? Number(ev.step) : undefined,
            ts: Number(ev.ts ?? 0) || 0,
          });
        }
      }
      if (ev.kind === "tool_end") {
        const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
        if (callId) {
          const prev = toolEventsById.get(callId);
          const rawRes = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
          toolEventsById.set(callId, {
            callId,
            name: String(ev.tool ?? prev?.name ?? "tool"),
            args: prev?.args,
            result: rawRes,
            durationMs: Number(ev.duration_ms ?? prev?.durationMs ?? 0) || 0,
            status: ev.skipped
              ? "skipped"
              : ev.repeat_failure || ev.ok === false || (ev.ok !== true && isToolResultFailure(rawRes, ev.error))
                ? "fail"
                : "ok",
            hasEnd: true,
            repeatFailure: Boolean(ev.repeat_failure),
            step: ev.step != null ? Number(ev.step) : prev?.step,
            ts: prev?.ts || Number(ev.ts ?? 0) || 0,
          });
        }
      }
      if (ev.kind === "status_change" && ev.status) {
        roundStatus = ev.status === "error" && String(roundStatus) === "validation_failed" ? "validation_failed" : ev.status;
      }
      if (ev.kind === "budget_exceeded") {
        roundStatus = "stopped";
      }
      if (ev.kind === "task_completion") {
        roundStatus = ev.validation === "failed" ? "validation_failed" : (ev.status || "completed");
      }
      if (ev.kind === "error" || ev.kind === "failure_breaker") {
        roundStatus = "error";
      }
      const curRound = eventRounds[eventRounds.length - 1];
      if (curRound) {
        curRound.status = roundStatus;
        if (
          terminalStatuses.has(roundStatus) &&
          (ev.kind === "status_change" || ev.kind === "task_completion" || ev.kind === "error" || ev.kind === "failure_breaker" || ev.kind === "budget_exceeded")
        ) {
          curRound.endedAt ||= Number(ev.ts) || 0;
        }
      }
    }

    const toolResultById = new Map<string, { content: string; name: string }>();
    for (const message of history) {
      if (message?.role === "tool" && message.tool_call_id) {
        toolResultById.set(String(message.tool_call_id), {
          content: String(message.content ?? ""),
          name: String(message.name ?? ""),
        });
      }
    }

    const olderTurns: Turn[] = [];
    for (let mIdx = 0; mIdx < history.length; mIdx += 1) {
      const message = history[mIdx];
      const absIdx = msgOffset + mIdx;
      const role = message?.role;
      if (role === "user") {
        const rawContent = String(message?.content ?? "");
        const strippedNote = stripOperatorNote(rawContent);
        const { text, steered: prefixSteered } = stripSteerPrefix(strippedNote);
        const steered = Boolean(message?.steered) || prefixSteered;
        const userAtts = normalizeChatAttachments(message?.attachments);
        if ((!text.trim() && userAtts.length === 0) || (!steered && /^\[(?:熔断|恢复信息|系统|内部|提示)/.test(text))) continue;
        const userRefs = mergeChatReferences(
          normalizeChatReferences(message?.references),
          parseOperatorReferences(rawContent),
        );
        olderTurns.push({
          id: `u_m${absIdx}`,
          role: "user",
          text,
          reasoning: "",
          tools: [],
          steps: [],
          ...(steered ? { steered: true } : {}),
          ...(userRefs.length ? { references: userRefs } : {}),
          ...(userAtts.length ? { attachments: userAtts } : {}),
          ts: Number(message?.ts ?? 0),
        });
      } else if (role === "assistant") {
        const text = String(message?.content ?? "");
        const reasoning = String(message?.reasoning ?? message?.reasoning_content ?? "");
        const rawTcs = Array.isArray(message?.tool_calls) ? message.tool_calls : [];
        if (!text.trim() && !reasoning.trim() && rawTcs.length === 0) continue;
        const msgId = message?.msg_id ? String(message.msg_id) : "";
        const rMeta = msgId ? reasoningMetaByMsgId.get(msgId) : undefined;
        const stepTs = Number(message?.ts ?? rMeta?.ts ?? 0);
        const assistant = currentAssistant(olderTurns, stepTs, `m${absIdx}`);
        const steps = assistant.steps ?? (assistant.steps = []);
        const tools: ToolCall[] = rawTcs.map((tc: any, idx: number) => {
          const callId = String(tc?.id ?? `tc_m${absIdx}_${steps.length}_${idx}`);
          const name = String(tc?.name ?? tc?.function?.name ?? "tool");
          let args = tc?.arguments ?? tc?.function?.arguments;
          if (typeof args === "string") {
            try {
              args = JSON.parse(args);
            } catch {
              /* keep raw string */
            }
          }
          const evMeta = toolEventsById.get(callId);
          const msgRes = toolResultById.get(callId);
          const rawResult = evMeta?.result || msgRes?.content || "";
          const usedRef = extractToolReference(name, msgRes?.content || rawResult);
          if (usedRef) {
            assistant.references = mergeChatReferences(assistant.references, [usedRef]);
          }
          const callStatus: ToolCall["status"] = evMeta?.hasEnd
            ? evMeta.status
            : msgRes
              ? (isToolResultFailure(rawResult) ? "fail" : "ok")
              : "ok";
          return {
            callId,
            name,
            args: args ?? evMeta?.args,
            result: rawResult ? rawResult.slice(0, 1200) : "",
            status: callStatus,
            startedAt: evMeta?.ts || stepTs || undefined,
            durationMs: evMeta?.durationMs || undefined,
            repeatFailure: evMeta?.repeatFailure,
            step: evMeta?.step ?? (typeof message?.step === "number" ? message.step : undefined),
          };
        });
        const stepObj: TurnStep = {
          id: msgId || `s_m${absIdx}_${steps.length}`,
          step: typeof message?.step === "number" ? message.step : rMeta?.step,
          msgId: msgId || undefined,
          reasoning,
          reasoningDurationMs: Number(message?.reasoning_ms ?? rMeta?.durationMs ?? 0) || undefined,
          text,
          tools,
          ts: stepTs || tools[0]?.startedAt || 0,
        };
        steps.push(stepObj);
        syncTurnDerived(assistant);
      }
    }

    const olderUserTurns = olderTurns.filter((turn) => turn.role === "user" && !turn.steered);
    const roundAssistants: (Turn | null)[] = [];
    let assistCursor = -1;
    for (const turn of olderTurns) {
      if (turn.role === "user" && !turn.steered) {
        assistCursor += 1;
        roundAssistants[assistCursor] = null;
      } else if (turn.role === "assistant" && assistCursor >= 0) {
        roundAssistants[assistCursor] = turn;
      }
    }
    const tsOffset = olderUserTurns.length - userEventTs.length;
    for (let j = 0; j < userEventTs.length; j += 1) {
      const targetIdx = tsOffset + j;
      if (targetIdx >= 0 && targetIdx < olderUserTurns.length) {
        if (!olderUserTurns[targetIdx].ts && userEventTs[j] > 0) {
          olderUserTurns[targetIdx].ts = userEventTs[j];
        }
        if (userEventRefs[j]?.length) {
          olderUserTurns[targetIdx].references = mergeChatReferences(olderUserTurns[targetIdx].references, userEventRefs[j]);
        }
        if (roundUsedRefs[j]?.length) {
          const dst = roundAssistants[targetIdx];
          if (dst) dst.references = mergeChatReferences(dst.references, roundUsedRefs[j]);
        }
      }
    }

    const assistantToolCounts: number[] = [];
    let roundCursor = -1;
    for (const turn of olderTurns) {
      if (turn.role === "user" && !turn.steered) {
        roundCursor += 1;
        assistantToolCounts[roundCursor] = 0;
      } else if (turn.role === "assistant" && roundCursor >= 0) {
        assistantToolCounts[roundCursor] += turn.tools.length;
      }
    }
    const olderPlanRounds: PlanRound[] = olderUserTurns.map((turn, idx) => ({
      index: roundOffset + idx + 1,
      goal: turn.text,
      startedAt: turn.ts,
      endedAt: 0,
      status: "completed",
      toolCount: assistantToolCounts[idx] ?? 0,
      checkpoints: [],
    }));
    const prOffset = olderPlanRounds.length - eventRounds.length;
    for (let j = 0; j < eventRounds.length; j += 1) {
      const targetIdx = prOffset + j;
      if (targetIdx < 0 || targetIdx >= olderPlanRounds.length) continue;
      const src = eventRounds[j];
      const dst = olderPlanRounds[targetIdx];
      dst.startedAt = src.startedAt || dst.startedAt;
      dst.endedAt = src.endedAt;
      dst.toolCount = Math.max(dst.toolCount, src.toolCount);
      dst.checkpoints = src.checkpoints.slice();
      dst.status = terminalStatuses.has(src.status) ? src.status : "completed";
    }

    set((s) => {
      const latest = s.byRun[runId];
      if (!latest) return s;
      const latestWin = latest.historyWindow;
      if (latestWin && nextWin.msgStart >= latestWin.msgStart) {
        return {
          byRun: {
            ...s.byRun,
            [runId]: { ...latest, loadingOlder: opts?.keepLoading ? latest.loadingOlder : false },
          },
        };
      }
      const existingTurnIds = new Set(latest.turns.map((t) => t.id));
      const uniqueOlderTurns = olderTurns.filter((t) => !existingTurnIds.has(t.id));
      const existingRoundIdxs = new Set(latest.planRounds.map((r) => r.index));
      const uniqueOlderRounds = olderPlanRounds.filter((r) => !existingRoundIdxs.has(r.index));
      let mergedToolPlans = olderToolPlans.slice();
      for (const batch of latest.toolPlans) {
        mergedToolPlans = appendToolPlanBatch(mergedToolPlans, batch);
      }
      const mergedToolSummary = nextWin.toolSummary ?? latestWin?.toolSummary;
      const mergedWin: HistoryWindow = {
        msgStart: nextWin.msgStart,
        msgEnd: Math.max(latestWin?.msgEnd ?? 0, nextWin.msgEnd),
        totalMessages: Math.max(latestWin?.totalMessages ?? 0, nextWin.totalMessages),
        roundStart: nextWin.roundStart,
        roundEnd: Math.max(latestWin?.roundEnd ?? 0, nextWin.roundEnd),
        totalRounds: Math.max(latestWin?.totalRounds ?? 0, nextWin.totalRounds),
        hasMore: nextWin.hasMore,
        remainingRounds: nextWin.remainingRounds,
        totalToolCalls: Math.max(latestWin?.totalToolCalls ?? 0, nextWin.totalToolCalls, latest.toolCallsCount),
        ...(mergedToolSummary ? { toolSummary: mergedToolSummary } : {}),
      };
      return {
        byRun: {
          ...s.byRun,
          [runId]: {
            ...latest,
            turns: [...uniqueOlderTurns, ...latest.turns],
            planRounds: [...uniqueOlderRounds, ...latest.planRounds],
            toolPlans: mergedToolPlans,
            toolCallsCount: Math.max(latest.toolCallsCount, mergedWin.totalToolCalls),
            loadingOlder: opts?.keepLoading ? latest.loadingOlder : false,
            historyWindow: mergedWin,
          },
        },
      };
    });
  },
  apply: (runId, ev) => {
    const kind = ev?.proposal_id && VAULT_KINDS.includes(ev.kind)
      ? "vault_proposal_created"
      : String(ev?.kind ?? "");
    if (!kind) return;
    const isEphemeralDelta = kind === "assistant_delta" || kind === "reasoning_delta";
    if (!isEphemeralDelta) {
      if (!flushingDeltas) flushPendingDeltas(runId);
      const k = keyOf(runId, ev);
      if (ev.ts && seen.has(k)) return;
      if (ev.ts) seen.set(k, Date.now());
    }

    const cur = get().byRun[runId] ?? emptySlice();
    let turns = cur.turns;
    let turnsCloned = false;
    const ensureTurns = () => {
      if (!turnsCloned) {
        turns = cur.turns.slice();
        if (turns.length > 0) turns[turns.length - 1] = { ...turns[turns.length - 1] };
        turnsCloned = true;
      }
      return turns;
    };
    let pendingSteers = cur.pendingSteers ?? [];
    let browserPreviews = cur.browserPreviews;
    let lastBudgetMessage = cur.lastBudgetMessage ?? "";
    let stopReason: StopReasonInfo | null = cur.stopReason ?? null;
    let status = cur.status;
    let startedAt = cur.startedAt;
    let pending = cur.pendingProposals;
    let resolvedProposalIds = cur.resolvedProposalIds ?? {};
    let toolCallsCount = cur.toolCallsCount;
    let checkpoint = cur.checkpoint;
    let workflowPlan = cur.workflowPlan;
    let toolPlans = cur.toolPlans ?? [];
    let validationReport = cur.validationReport ?? null;
    let workflowStall = cur.workflowStall ?? null;
    let activity = cur.activity;
    let historyWindow = cur.historyWindow;
    let planRounds = cur.planRounds;
    let planRoundsCloned = false;
    const ensurePlanRounds = () => {
      if (!planRoundsCloned) {
        planRounds = cur.planRounds.map((round) => ({ ...round }));
        planRoundsCloned = true;
      }
      return planRounds;
    };
    let usage = cur.usage;

    const pushAssistant = () => {
      const turn = currentAssistant(ensureTurns(), Number(ev.ts) || nowTs(), ev.msg_id);
      turn.streaming = true;
      return turn;
    };

    switch (kind) {
      case "thinking": {
        status = "running";
        activity = "thinking";
        stopReason = null;
        const t = pushAssistant();
        const { steps } = ensureStepForEvent(t, ev, { createNew: true });
        t.steps = steps;
        syncTurnDerived(t);
        break;
      }
      case "user_message": {
        status = "running";
        startedAt = Number(ev.ts) || nowTs();
        activity = "thinking";
        checkpoint = null;
        workflowStall = null;
        validationReport = null;
        pendingSteers = [];
        lastBudgetMessage = "";
        stopReason = null;
        const rawUserText = String(ev.content ?? ev.text ?? "");
        const cleanText = stripOperatorNote(rawUserText);
        const userRefs = mergeChatReferences(
          normalizeChatReferences(ev.references),
          parseOperatorReferences(rawUserText),
        );
        const userAtts = normalizeChatAttachments(ev.attachments);
        const rounds = ensurePlanRounds();
        const prevRound = rounds[rounds.length - 1];
        if (prevRound && !terminalStatuses.has(prevRound.status)) {
          prevRound.status = "completed";
          prevRound.endedAt ||= startedAt;
        }
        rounds.push({
          index: (rounds[rounds.length - 1]?.index ?? 0) + 1,
          goal: cleanText,
          startedAt,
          endedAt: 0,
          status: "running",
          toolCount: 0,
          checkpoints: [],
        });
        if (historyWindow) {
          historyWindow = {
            ...historyWindow,
            roundEnd: historyWindow.roundEnd + 1,
            totalRounds: historyWindow.totalRounds + 1,
          };
        }
        ensureTurns().push({
          id: `u_${ev.msg_id || Math.random().toString(36).slice(2, 8)}`,
          role: "user",
          text: cleanText,
          reasoning: "",
          tools: [],
          steps: [],
          ...(userRefs.length ? { references: userRefs } : {}),
          ...(userAtts.length ? { attachments: userAtts } : {}),
          ts: startedAt,
        });
        break;
      }
      case "assistant_delta": {
        activity = "thinking";
        const t = pushAssistant();
        const { steps, index } = ensureStepForEvent(t, ev);
        const stepObj = steps[index];
        const ts = Number(ev.ts) || nowTs();
        if (stepObj.reasoningStreaming) {
          stepObj.reasoningStreaming = false;
          if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
            stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
          }
        }
        stepObj.textStreaming = true;
        stepObj.text += String(ev.delta ?? "");
        t.steps = steps;
        syncTurnDerived(t);
        break;
      }
      case "assistant_message": {
        const t = pushAssistant();
        const content = String(ev.content ?? ev.text ?? "");
        const { steps, index } = ensureStepForEvent(t, ev);
        const stepObj = steps[index];
        const ts = Number(ev.ts) || nowTs();
        if (stepObj.reasoningStreaming) {
          stepObj.reasoningStreaming = false;
          if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
            stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
          }
        }
        stepObj.text = content;
        stepObj.textStreaming = false;
        stepObj.hasToolCalls = Boolean(ev.has_tool_calls) || stepObj.tools.length > 0;
        t.steps = steps;
        t.streaming = Boolean(ev.has_tool_calls);
        syncTurnDerived(t);
        break;
      }
      case "reasoning_delta": {
        status = "running";
        activity = "thinking";
        const t = pushAssistant();
        const { steps, index } = ensureStepForEvent(t, ev);
        const stepObj = steps[index];
        const ts = Number(ev.ts) || nowTs();
        if (!stepObj.reasoningStartedAt) stepObj.reasoningStartedAt = ts;
        stepObj.reasoningStreaming = true;
        stepObj.reasoning += String(ev.delta ?? "");
        t.steps = steps;
        syncTurnDerived(t);
        break;
      }
      case "reasoning": {
        const t = pushAssistant();
        const { steps, index } = ensureStepForEvent(t, ev);
        const stepObj = steps[index];
        const ts = Number(ev.ts) || nowTs();
        const incoming = String(ev.content ?? ev.text ?? "");
        if (!stepObj.reasoning || incoming.length > stepObj.reasoning.length) {
          stepObj.reasoning = incoming;
        }
        stepObj.reasoningStreaming = false;
        const explicitMs = Number(ev.duration_ms ?? 0);
        if (explicitMs > 0) {
          stepObj.reasoningDurationMs = explicitMs;
        } else if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
          stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
        }
        t.steps = steps;
        syncTurnDerived(t);
        break;
      }
      case "tool_start": {
        activity = "tools";
        const t = pushAssistant();
        const ts = Number(ev.ts) || nowTs();
        const { steps, index } = ensureStepForEvent(t, ev);
        const stepObj = steps[index];
        if (stepObj.reasoningStreaming) {
          stepObj.reasoningStreaming = false;
          if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
            stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
          }
        }
        stepObj.textStreaming = false;
        const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? `c${t.tools.length}`);
        const alreadyExists = stepObj.tools.some((item) => item.callId === callId);
        if (!alreadyExists) {
          toolCallsCount += 1;
          if (planRounds.length > 0) {
            const rounds = ensurePlanRounds();
            rounds[rounds.length - 1].toolCount += 1;
          }
          const call: ToolCall = {
            callId,
            name: String(ev.tool ?? ev.name ?? "tool"),
            args: ev.arguments ?? ev.args,
            status: "running",
            startedAt: ts,
            step: ev.step != null ? Number(ev.step) : stepObj.step,
          };
          stepObj.tools = [...stepObj.tools, call];
        }
        t.steps = steps;
        syncTurnDerived(t);
        break;
      }
      case "tool_end": {
        activity = "tools";
        const t = pushAssistant();
        const ts = Number(ev.ts) || nowTs();
        const id = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
        const { steps, index } = ensureStepForEvent(t, ev, { callId: id || undefined });
        const stepObj = steps[index];
        const rawResult = String(ev.result_preview ?? ev.result ?? "");
        const nextStatus: ToolCall["status"] = ev.skipped
          ? "skipped"
          : ev.repeat_failure || ev.ok === false || (ev.ok !== true && isToolResultFailure(rawResult, ev.error))
            ? "fail"
            : "ok";
        let matched = false;
        let matchedToolName = "";
        stepObj.tools = stepObj.tools.map((c) => {
          if (c.callId === id || (!id && !matched && c.status === "running")) {
            matched = true;
            matchedToolName = c.name;
            const durationMs = Number(ev.duration_ms ?? 0) || (c.startedAt ? Math.max(1, Math.round((ts - c.startedAt) * 1000)) : 0);
            return {
              ...c,
              status: nextStatus,
              result: rawResult,
              endedAt: ts,
              durationMs: durationMs || c.durationMs,
              repeatFailure: Boolean(ev.repeat_failure),
            };
          }
          return c;
        });
        if (!matched && id) {
          stepObj.tools = [
            ...stepObj.tools,
            {
              callId: id,
              name: String(ev.tool ?? ev.name ?? "tool"),
              status: nextStatus,
              result: rawResult,
              startedAt: ts,
              endedAt: ts,
              durationMs: Number(ev.duration_ms ?? 0) || undefined,
              repeatFailure: Boolean(ev.repeat_failure),
              step: ev.step != null ? Number(ev.step) : stepObj.step,
            },
          ];
        }
        t.steps = steps;
        if (nextStatus === "ok") {
          const endedTool = String(ev.tool ?? ev.name ?? matchedToolName ?? "").trim();
          if (shouldClearStallOnToolOk(endedTool, workflowStall)) {
            workflowStall = null;
          }
          const usedRef = extractToolReference(endedTool, rawResult);
          if (usedRef) t.references = mergeChatReferences(t.references, [usedRef]);
        }
        syncTurnDerived(t);
        break;
      }
      case "reference_used": {
        const usedRef = normalizeOneChatReference(ev);
        if (usedRef) {
          const t = pushAssistant();
          t.references = mergeChatReferences(t.references, [usedRef]);
        }
        break;
      }
      case "waiting_for_human": {
        const t = pushAssistant();
        t.steps = stopStepsStreaming(t, Number(ev.ts) || nowTs());
        t.streaming = false;
        t.reference = undefined;
        t.hitl = normalizeHitlSpec(ev, nowTs());
        status = "waiting_for_human";
        break;
      }
      case "reference_requested": {
        const t = pushAssistant();
        t.steps = stopStepsStreaming(t, Number(ev.ts) || nowTs());
        t.streaming = false;
        t.hitl = undefined;
        const rawDetail = ev.detail && typeof ev.detail === "object" ? ev.detail : undefined;
        t.reference = {
          requestId: String(ev.request_id || ""),
          tool: String(ev.tool || ""),
          target: String(ev.target || ""),
          label: String(ev.label || ""),
          kind: String(
            ev.target_kind ||
              (ev.tool === "vault_reference" || ev.tool === "vault_totp_code" || ev.tool === "vault_card_cvv"
                ? "vault"
                : "document")
          ),
          ...(rawDetail ? { detail: rawDetail } : {}),
        };
        status = "waiting_for_human";
        break;
      }
      case "reference_decision": {
        const reqId = String(ev.request_id || "");
        let matched = false;
        let hasAnyRef = false;
        for (let i = 0; i < turns.length; i += 1) {
          const ref = turns[i].reference;
          if (!ref) continue;
          hasAnyRef = true;
          if (!reqId || !ref.requestId || ref.requestId === reqId) {
            ensureTurns()[i] = { ...turns[i], reference: undefined };
            matched = true;
          }
        }
        if (matched || !hasAnyRef) {
          status = "running";
          stopReason = null;
        }
        break;
      }
      case "reference_timeout": {
        const reqId = String(ev.request_id || "");
        let matched = false;
        let hasAnyRef = false;
        for (let i = 0; i < turns.length; i += 1) {
          const ref = turns[i].reference;
          if (!ref) continue;
          hasAnyRef = true;
          if (!reqId || !ref.requestId || ref.requestId === reqId) {
            ensureTurns()[i] = { ...turns[i], reference: undefined };
            matched = true;
          }
        }
        if (matched || !hasAnyRef) {
          status = "running";
          stopReason = null;
          toast(tr("引用授权已超时，任务继续执行"));
        }
        break;
      }
      case "human_resumed": {
        for (let i = 0; i < turns.length; i += 1) {
          if (turns[i].hitl) ensureTurns()[i] = { ...turns[i], hitl: undefined };
        }
        status = "running";
        stopReason = null;
        break;
      }
      case "user_steer": {
        // Keep queued steers out of `turns` until `steer_applied` so the in-flight assistant
        // turn keeps receiving deltas, tool_end results, and live activity without splitting.
        const ts = Number(ev.ts) || nowTs();
        const steerText = stripOperatorNote(String(ev.content ?? ev.text ?? ""));
        const steerRefs = normalizeChatReferences(ev.references);
        const steerAtts = normalizeChatAttachments(ev.attachments);
        const steerId = String(ev.steer_id ?? "");
        if (!steerId || !pendingSteers.some((item) => item.steerId === steerId)) {
          pendingSteers = [
            ...pendingSteers,
            {
              id: `u_steer_${steerId || Math.random().toString(36).slice(2, 8)}`,
              role: "user",
              text: steerText,
              reasoning: "",
              tools: [],
              steps: [],
              steered: true,
              steerPending: true,
              ...(steerId ? { steerId } : {}),
              ...(steerRefs.length ? { references: steerRefs } : {}),
              ...(steerAtts.length ? { attachments: steerAtts } : {}),
              ts,
            },
          ];
        }
        break;
      }
      case "steer_applied": {
        const ts = Number(ev.ts) || nowTs();
        const applied = new Set(Array.isArray(ev.steer_ids) ? ev.steer_ids.map(String) : []);
        const prev = cloneLastAssistant(ensureTurns());
        if (prev) {
          prev.streaming = false;
          prev.steps = stopStepsStreaming(prev, ts);
        }
        const matched: Turn[] = [];
        const remaining: Turn[] = [];
        for (const item of pendingSteers) {
          if (!applied.size || !item.steerId || applied.has(item.steerId)) {
            matched.push({ ...item, steerPending: false });
          } else {
            remaining.push(item);
          }
        }
        pendingSteers = remaining;
        if (matched.length === 1) {
          ensureTurns().push(matched[0]);
        } else if (matched.length > 1) {
          const mergedRefs = matched.reduce<ChatReference[]>(
            (acc, item) => mergeChatReferences(acc, item.references ?? []),
            []
          );
          const mergedAtts = matched.reduce<ChatAttachment[]>(
            (acc, item) => mergeChatAttachments(acc, item.attachments ?? []),
            []
          );
          ensureTurns().push({
            ...matched[matched.length - 1],
            text: matched.map((item) => item.text).filter(Boolean).join("\n\n"),
            steerPending: false,
            ...(mergedRefs.length ? { references: mergedRefs } : {}),
            ...(mergedAtts.length ? { attachments: mergedAtts } : {}),
          });
        } else if (ev.content) {
          const steerRefs = normalizeChatReferences(ev.references);
          const steerAtts = normalizeChatAttachments(ev.attachments);
          const firstId = Array.isArray(ev.steer_ids) && ev.steer_ids[0] ? String(ev.steer_ids[0]) : "";
          ensureTurns().push({
            id: `u_steer_${firstId || Math.random().toString(36).slice(2, 8)}`,
            role: "user",
            text: stripOperatorNote(String(ev.content)),
            reasoning: "",
            tools: [],
            steps: [],
            steered: true,
            steerPending: false,
            ...(firstId ? { steerId: firstId } : {}),
            ...(steerRefs.length ? { references: steerRefs } : {}),
            ...(steerAtts.length ? { attachments: steerAtts } : {}),
            ts,
          });
        }
        break;
      }
      case "steer_dropped": {
        const dropped = new Set(Array.isArray(ev.steer_ids) ? ev.steer_ids.map(String) : []);
        pendingSteers = dropped.size
          ? pendingSteers.filter((item) => !item.steerId || !dropped.has(item.steerId))
          : [];
        break;
      }
      case "browser_frame": {
        const bid = String(ev.browser_id || "default").trim() || "default";
        const prev = browserPreviews?.[bid];
        const activePrev = prev?.active ? prev : undefined;
        browserPreviews = {
          ...(browserPreviews ?? {}),
          [bid]: {
            browserId: bid,
            url: String(ev.url || activePrev?.url || ""),
            title: String(ev.title || activePrev?.title || ""),
            action: String(ev.action || activePrev?.action || ""),
            ts: Number(ev.ts) || nowTs(),
            seq: Number(ev.seq ?? (prev?.seq ?? 0) + 1),
            hasImage: Boolean(ev.has_image),
            active: ev.active !== false,
          },
        };
        break;
      }
      case "browser_closed": {
        const closedId = String(ev.browser_id || "default").trim() || "default";
        const prev = browserPreviews?.[closedId];
        browserPreviews = {
          ...(browserPreviews ?? {}),
          [closedId]: {
            browserId: closedId,
            url: "",
            title: "",
            action: "",
            ts: Number(ev.ts) || nowTs(),
            seq: (prev?.seq ?? 0) + 1,
            hasImage: false,
            active: false,
          },
        };
        break;
      }
      case "budget_exceeded": {
        status = "stopped";
        pendingSteers = [];
        lastBudgetMessage = String(ev.message || "");
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "budget_exceeded",
          tr("已达到本轮执行预算上限，任务暂停。"),
          tr("可输入「继续」再开启一轮预算，或在会话右上角调高预算上限。"),
        );
        const t = cloneLastAssistant(ensureTurns());
        if (t) t.streaming = false;
        if (ev.message) toast(String(ev.message), true);
        break;
      }
      case "recovery_interrupted": {
        status = "stopped";
        pendingSteers = [];
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "server_restarted",
          tr("服务重启导致任务中断；未自动重放操作。"),
          tr("继续前请先核对外部实时状态，确认无误后再输入「继续」。"),
        );
        for (let i = 0; i < turns.length; i += 1) {
          if (turns[i].reference || turns[i].hitl) {
            ensureTurns()[i] = { ...turns[i], reference: undefined, hitl: undefined };
          }
        }
        const t = cloneLastAssistant(ensureTurns());
        if (t) t.streaming = false;
        break;
      }
      case "usage": {
        usage = { ...usage };
        usage.prompt_tokens = Number(ev.prompt_tokens ?? ev.totals?.prompt_tokens ?? usage.prompt_tokens);
        usage.completion_tokens = Number(ev.completion_tokens ?? ev.totals?.completion_tokens ?? usage.completion_tokens);
        usage.cached_tokens = Number(ev.cached_tokens ?? ev.totals?.cached_tokens ?? usage.cached_tokens);
        usage.calls = Number(ev.totals?.calls ?? usage.calls + 1);
        const lastPrompt = ev.last_turn_prompt_tokens ?? ev.totals?.last_turn_prompt_tokens ?? ev.turn?.prompt_tokens;
        if (typeof lastPrompt === "number" && Number.isFinite(lastPrompt) && lastPrompt > 0) {
          usage.last_turn_prompt_tokens = lastPrompt;
        }
        const ctxWin = ev.context_window ?? ev.totals?.context_window;
        if (typeof ctxWin === "number" && Number.isFinite(ctxWin) && ctxWin > 0) {
          usage.context_window = ctxWin;
        }
        const ctxEst = ev.context_window_estimated ?? ev.totals?.context_window_estimated;
        if (typeof ctxEst === "boolean") {
          usage.context_window_estimated = ctxEst;
        }
        const hasEstCost = "estimated_cost_usd" in ev || (ev.totals && "estimated_cost_usd" in ev.totals);
        const estCost = ev.estimated_cost_usd !== undefined ? ev.estimated_cost_usd : ev.totals?.estimated_cost_usd;
        if (typeof estCost === "number" && Number.isFinite(estCost)) {
          usage.estimated_cost_usd = estCost;
        } else if (hasEstCost && estCost === null) {
          usage.estimated_cost_usd = null;
        }
        const limits = ev.totals?.budget_limits;
        if (limits && typeof limits === "object") {
          usage.budget_limits = limits;
        }
        break;
      }
      case "status_change": {
        const next = String(ev.status ?? "") as RunStatus;
        if (next) status = next;
        if (next === "running" || next === "waiting_for_human") {
          stopReason = null;
        } else if (next === "completed") {
          stopReason = ev.stop_code === "max_steps"
            ? mergeStopReason(stopReason, ev, "max_steps", tr("已达到本轮最大执行步数上限，任务暂停。"))
            : null;
        } else if (next === "stopped" || next === "error" || next === "validation_failed") {
          for (let i = 0; i < turns.length; i += 1) {
            if (turns[i].reference || turns[i].hitl) {
              ensureTurns()[i] = { ...turns[i], reference: undefined, hitl: undefined };
            }
          }
          const hasExplicit = Boolean(String(ev.reason ?? ev.note ?? "").trim() || ev.stop_code);
          if (hasExplicit) {
            const fallbackCode: StopReasonCode =
              next === "error" ? "runtime_error" : next === "validation_failed" ? "validation_failed" : "user_stopped";
            stopReason = mergeStopReason(
              stopReason,
              ev,
              fallbackCode,
              defaultStopReasonForStatus(next)?.message ?? tr("任务已停止。"),
            );
          } else if (!stopReason) {
            stopReason = defaultStopReasonForStatus(next);
          }
        }
        break;
      }
      case "task_checkpoint": {
        const recorded = readCheckpoint(ev.checkpoint);
        if (recorded) {
          checkpoint = recorded;
          if (planRounds.length > 0) {
            const rounds = ensurePlanRounds();
            const activeRound = rounds[rounds.length - 1];
            activeRound.checkpoints = appendCheckpoint(activeRound.checkpoints, recorded);
          }
        }
        break;
      }
      case "workflow_plan": {
        const parsedPlan = readWorkflowPlan(ev.plan ?? ev.workflow_plan);
        if (parsedPlan && isFresherWorkflowPlan(parsedPlan, workflowPlan)) {
          workflowPlan = parsedPlan;
        }
        break;
      }
      case "tool_plan": {
        const batch = readToolPlanBatch(ev);
        if (batch) {
          toolPlans = appendToolPlanBatch(toolPlans, batch);
        }
        break;
      }
      case "task_validation": {
        const parsedReport = readValidationReport(ev.report, Number(ev.ts ?? 0) || nowTs());
        if (parsedReport) {
          validationReport = parsedReport;
        }
        break;
      }
      case "workflow_stall": {
        const parsedStall = readWorkflowStall(ev);
        if (parsedStall) {
          workflowStall = parsedStall;
        }
        break;
      }
      case "vault_proposal_created":
      case "document_proposal_created":
      case "source_proposal_created": {
        const proposalId = String(ev.proposal_id ?? "");
        if (!proposalId || resolvedProposalIds[proposalId]) break;
        const nextTitle = String(ev.title ?? ev.filename ?? ev.site ?? "");
        const nextSite = String(ev.site ?? "");
        let updatedExisting = false;
        for (let tIdx = 0; tIdx < turns.length; tIdx += 1) {
          const turn = turns[tIdx];
          if (!turn.proposals?.length) continue;
          const idx = turn.proposals.findIndex((item) => item.proposalId === proposalId);
          if (idx >= 0) {
            ensureTurns()[tIdx] = {
              ...turn,
              proposals: turn.proposals.map((item, i) =>
                i === idx
                  ? {
                      ...item,
                      title: nextTitle || item.title,
                      site: nextSite || item.site,
                      revision: (item.revision ?? 1) + 1,
                    }
                  : item
              ),
            };
            updatedExisting = true;
            break;
          }
        }
        if (!updatedExisting) {
          pending += 1;
          const turn = currentAssistant(ensureTurns(), Number(ev.ts) || nowTs());
          turn.proposals = [...(turn.proposals ?? []), {
            kind:
              kind === "vault_proposal_created"
                ? "credential"
                : kind === "source_proposal_created"
                ? "source_code"
                : "document",
            proposalId,
            title: nextTitle,
            site: nextSite,
            revision: 1,
          }];
        }
        break;
      }
      case "proposal_resolved": {
        const proposalId = String(ev.proposal_id ?? "").trim();
        if (!proposalId) break;
        const alreadyResolved = Boolean(resolvedProposalIds[proposalId]);
        let removed = false;
        for (let tIdx = 0; tIdx < turns.length; tIdx += 1) {
          const turn = turns[tIdx];
          if (!turn.proposals?.some((item) => item.proposalId === proposalId)) continue;
          removed = true;
          const remaining = turn.proposals.filter((item) => item.proposalId !== proposalId);
          ensureTurns()[tIdx] = {
            ...turn,
            proposals: remaining.length ? remaining : undefined,
          };
        }
        if (!alreadyResolved) {
          resolvedProposalIds = { ...resolvedProposalIds, [proposalId]: true };
          if (removed) {
            pending = Math.max(0, pending - 1);
          }
        }
        break;
      }
      case "failure_breaker": {
        status = "error";
        const t = cloneLastAssistant(ensureTurns());
        if (t) t.streaming = false;
        break;
      }
      case "error": {
        status = "error";
        stopReason = mergeStopReason(
          stopReason,
          ev,
          "runtime_error",
          tr("任务在执行过程中发生异常并中断。"),
        );
        const t = cloneLastAssistant(ensureTurns());
        if (t) t.streaming = false;
        break;
      }
      case "task_completion": {
        status = (ev.validation === "failed" ? "validation_failed" : String(ev.status ?? "completed")) as RunStatus;
        if (status === "validation_failed") {
          stopReason = mergeStopReason(
            stopReason,
            ev,
            "validation_failed",
            tr("验收未通过，请核对结果（或输入「继续」补全校验）。"),
          );
        } else if (status === "completed" && stopReason?.code !== "max_steps") {
          stopReason = null;
        }
        const t = cloneLastAssistant(ensureTurns());
        if (t) t.streaming = false;
        break;
      }
      default:
        break;
    }

    if (status !== "waiting_for_human") {
      for (let i = 0; i < turns.length; i += 1) {
        if (turns[i].hitl || turns[i].reference) {
          ensureTurns()[i] = { ...turns[i], hitl: undefined, reference: undefined };
        }
      }
    }
    const terminal = terminalStatuses.has(status);
    if (terminal && pendingSteers.length) pendingSteers = [];
    if (terminal) workflowStall = null;
    if (terminal) {
      const assistant = cloneLastAssistant(ensureTurns());
      if (assistant) {
        assistant.streaming = false;
        assistant.steps = stopStepsStreaming(assistant, Number(ev.ts) || nowTs());
      }
    }
    const endedAt = terminal ? cur.endedAt || Number(ev.ts) || nowTs() : 0;
    const prevLatestRound = planRounds[planRounds.length - 1];
    if (
      prevLatestRound &&
      (prevLatestRound.status !== status || (terminal && !prevLatestRound.endedAt && endedAt))
    ) {
      const rounds = ensurePlanRounds();
      const latestRound = rounds[rounds.length - 1];
      latestRound.status = status;
      if (terminal) latestRound.endedAt ||= endedAt;
    }
    set((s) => ({
      byRun: { ...s.byRun, [runId]: { ...cur, turns, pendingSteers, browserPreviews, resolvedProposalIds, lastBudgetMessage, stopReason, status, startedAt, endedAt, usage, pendingProposals: pending, toolCallsCount, checkpoint, workflowPlan, toolPlans, validationReport, workflowStall, planRounds, activity, historyWindow } },
    }));
  },
}));

export const useRunSlice = (runId: string) => useEvents((s) => s.byRun[runId]);

type QueuedDelta = { runId: string; ev: any };
let pendingDeltas: QueuedDelta[] = [];
let flushRafId: number | null = null;
let flushTimerId: number | null = null;
let flushingDeltas = false;

function cancelScheduledDeltaFlush() {
  if (flushRafId !== null && typeof window !== "undefined") {
    window.cancelAnimationFrame(flushRafId);
    flushRafId = null;
  }
  if (flushTimerId !== null && typeof window !== "undefined") {
    window.clearTimeout(flushTimerId);
    flushTimerId = null;
  }
}

export function dropPendingDeltas(runId?: string) {
  if (!pendingDeltas.length) return;
  if (!runId) {
    pendingDeltas = [];
    cancelScheduledDeltaFlush();
    return;
  }
  pendingDeltas = pendingDeltas.filter((item) => item.runId !== runId);
  if (!pendingDeltas.length) cancelScheduledDeltaFlush();
}

export function flushPendingDeltas(runId?: string) {
  if (flushingDeltas || !pendingDeltas.length) return;
  let batch: QueuedDelta[];
  if (runId) {
    batch = [];
    const rest: QueuedDelta[] = [];
    for (const item of pendingDeltas) {
      if (item.runId === runId) batch.push(item);
      else rest.push(item);
    }
    pendingDeltas = rest;
    if (!pendingDeltas.length) cancelScheduledDeltaFlush();
    if (!batch.length) return;
  } else {
    cancelScheduledDeltaFlush();
    batch = pendingDeltas;
    pendingDeltas = [];
  }
  flushingDeltas = true;
  try {
    const apply = useEvents.getState().apply;
    for (const item of batch) {
      apply(item.runId, item.ev);
    }
  } finally {
    flushingDeltas = false;
  }
}

function scheduleDeltaFlush() {
  if (flushRafId !== null || flushTimerId !== null) return;
  if (typeof window === "undefined") {
    flushPendingDeltas();
    return;
  }
  if (document.hidden || typeof window.requestAnimationFrame !== "function") {
    flushTimerId = window.setTimeout(() => flushPendingDeltas(), 50);
  } else {
    flushRafId = window.requestAnimationFrame(() => flushPendingDeltas());
  }
}

export function enqueueStreamDelta(runId: string, ev: any) {
  const kind = String(ev?.kind ?? "");
  const delta = String(ev?.delta ?? "");
  if (!runId || !delta || (kind !== "assistant_delta" && kind !== "reasoning_delta")) return;
  const last = pendingDeltas[pendingDeltas.length - 1];
  if (
    last &&
    last.runId === runId &&
    last.ev.kind === kind &&
    (last.ev.msg_id ?? "") === (ev?.msg_id ?? "") &&
    (last.ev.step ?? "") === (ev?.step ?? "")
  ) {
    last.ev = {
      ...last.ev,
      delta: `${String(last.ev.delta ?? "")}${delta}`,
      ts: ev?.ts ?? last.ev.ts,
    };
  } else {
    pendingDeltas.push({ runId, ev: { ...ev, delta } });
  }
  scheduleDeltaFlush();
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && pendingDeltas.length) {
      flushPendingDeltas();
    }
  });
}

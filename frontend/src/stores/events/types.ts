import type {
  BudgetLimits,
  ChatAttachment,
  ChatReference,
  ForkedFromInfo,
  HitlResumePayload,
  Prompt,
  RunStatus,
  StopReasonInfo,
  TaskValidationReport,
  ToolPlanBatch,
  Turn,
  WorkflowPlan,
  WorkflowStallInfo,
} from "@/lib/types";

export interface TaskCheckpoint {
  label: string;
  completed: string[];
  nextAction: string;
  acceptanceCriteria: string[];
  savedAt: number;
}

export interface ContextCompactionInfo {
  summary: string;
  coveredMessages: number;
  compactedTurns: number;
  preTokens: number;
  postTokens: number;
  trigger: "auto" | "manual" | "overflow_recovery";
  compactionCount: number;
  usedLlm: boolean;
  compactedAt: number;
}

export interface SiteMemoryDoc {
  id: string;
  site: string;
  title: string;
  confidence?: string;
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

export interface ContextBreakdown {
  system_tokens: number;
  skills_tokens: number;
  history_tokens: number;
  tools_tokens: number;
  total_tokens: number;
}

export interface RunUsageState {
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  calls: number;
  last_turn_prompt_tokens: number;
  context_window: number;
  context_window_estimated: boolean;
  estimated_cost_usd: number | null;
  budget_limits?: BudgetLimits;
  context_breakdown?: ContextBreakdown;
  forked_from?: ForkedFromInfo;
}

export interface BrowserPreviewState {
  browserId: string;
  url: string;
  title: string;
  action: string;
  engine?: string;
  ts: number;
  seq: number;
  hasImage: boolean;
  active: boolean;
}

export interface BrowserActionState {
  browserId: string;
  action: string;
  label: string;
  active: boolean;
  ts: number;
  url?: string;
  title?: string;
}

export interface BatchCaseProgress {
  index: number;
  ok: boolean;
  proxy_ip?: string;
  proxy_country?: string;
  mail_status?: string;
  exit_code?: number;
  error?: string;
}

export interface BatchProgressState {
  toolCallId: string;
  completed: number;
  succeeded: number;
  failed: number;
  total: number;
  latestCase?: BatchCaseProgress;
  cases: BatchCaseProgress[];
  updatedAt: number;
}

export interface RunSlice {
  turns: Turn[];
  pendingSteers: Turn[];
  browserPreviews?: Record<string, BrowserPreviewState>;
  browserActions?: Record<string, BrowserActionState>;
  batchProgress?: Record<string, BatchProgressState>;
  resolvedProposalIds?: Record<string, true>;
  lastBudgetMessage?: string;
  stopReason?: StopReasonInfo | null;
  toolCallsCount: number;
  toolsRevision?: number;
  usage: RunUsageState;
  status: RunStatus;
  startedAt: number;
  endedAt: number;
  pendingProposals: number;
  checkpoint: TaskCheckpoint | null;
  workflowPlan: WorkflowPlan | null;
  compaction: ContextCompactionInfo | null;
  forkedFrom?: ForkedFromInfo | null;
  siteMemories: SiteMemoryDoc[];
  compacting?: boolean;
  planActionBusy: { stepId: string; action: "focus" | "skip" | "retry" } | null;
  toolPlans: ToolPlanBatch[];
  validationReport: TaskValidationReport | null;
  workflowStall: WorkflowStallInfo | null;
  planRounds: PlanRound[];
  activity: "thinking" | "tools";
  lastEventSeq?: number;
  resuming?: boolean;
  takingOver?: boolean;
  takeoverPending?: boolean;
  hydrated?: boolean;
  hydratedUpdatedAt?: number;
  loadingInitial?: boolean;
  loadingOlder?: boolean;
  historyWindow?: HistoryWindow;
}

export interface EventsState {
  byRun: Record<string, RunSlice>;
  ensure: (runId: string) => RunSlice;
  setLoadingInitial: (runId: string, loading: boolean) => void;
  setLoadingOlder: (runId: string, loading: boolean) => void;
  setBrowserPreview: (runId: string, preview: BrowserPreviewState) => void;
  markProposalResolved: (proposalId: string, runId?: string) => void;
  hydrate: (runId: string, turns: Turn[], status?: RunStatus) => void;
  apply: (runId: string, ev: any) => void;
  recordOptimisticSteer: (
    runId: string,
    payload: {
      steerId: string;
      content: string;
      references?: ChatReference[];
      attachments?: ChatAttachment[];
    }
  ) => void;
  replay: (
    runId: string,
    events: any[],
    status?: RunStatus,
    usage?: Partial<RunUsageState>,
    messages?: any[],
    pendingProposals?: Prompt[],
    checkpoint?: unknown,
    historyWindow?: RawHistoryWindow,
    updatedAt?: number,
    workflowPlan?: unknown,
    savedCompaction?: unknown
  ) => void;
  compactContext: (runId: string) => Promise<boolean>;
  updateRunBudget: (runId: string, limits: BudgetLimits) => Promise<boolean>;
  prependHistory: (
    runId: string,
    events: any[],
    messages?: any[],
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
  requestTakeover: (runId: string, browserId?: string, reason?: string) => Promise<boolean>;
  resolveReference: (
    runId: string,
    decision: "approve" | "deny",
    scope: "once" | "session",
    requestId?: string
  ) => Promise<boolean>;
  reset: (runId: string) => void;
}

export const terminalStatuses = new Set<RunStatus>(["completed", "validation_failed", "stopped", "error"]);

export const emptyUsage = (): RunUsageState => ({
  prompt_tokens: 0,
  completion_tokens: 0,
  cached_tokens: 0,
  calls: 0,
  last_turn_prompt_tokens: 0,
  context_window: 0,
  context_window_estimated: true,
  estimated_cost_usd: null,
});

export const emptySlice = (): RunSlice => ({
  turns: [],
  pendingSteers: [],
  browserPreviews: {},
  browserActions: {},
  batchProgress: {},
  resolvedProposalIds: {},
  lastBudgetMessage: "",
  stopReason: null,
  toolCallsCount: 0,
  toolsRevision: 0,
  usage: emptyUsage(),
  status: "idle",
  startedAt: 0,
  endedAt: 0,
  pendingProposals: 0,
  checkpoint: null,
  workflowPlan: null,
  compaction: null,
  siteMemories: [],
  planActionBusy: null,
  toolPlans: [],
  validationReport: null,
  workflowStall: null,
  planRounds: [],
  activity: "thinking",
  lastEventSeq: 0,
});

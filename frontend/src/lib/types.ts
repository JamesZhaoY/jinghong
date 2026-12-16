export type RunStatus =
  | "running" | "waiting_for_human" | "completed" | "validation_failed" | "stopped" | "error" | "idle";

export type StopReasonCode =
  | "user_stopped"
  | "budget_exceeded"
  | "max_steps"
  | "max_tokens_truncated"
  | "empty_turn"
  | "server_restarted"
  | "runtime_error"
  | "validation_failed"
  | "unknown";

export interface StopReasonInfo {
  code: StopReasonCode;
  message: string;
  hint?: string;
  errorType?: string;
  ts?: number;
}

export interface RunMeta {
  id: string;
  title: string;
  status: RunStatus | string;
  folder_id?: string;
  is_pinned?: number | boolean;
  is_archived?: number | boolean;
  created_at?: number;
  updated_at?: number;
  provider_id?: string;
  usage?: Usage;
}

export interface BudgetLimits {
  max_steps?: number;
  max_tokens?: number;
  max_cost_usd?: number;
}

export interface Usage {
  prompt_tokens?: number;
  completion_tokens?: number;
  cached_tokens?: number;
  calls?: number;
  total_tokens?: number;
  last_turn_prompt_tokens?: number;
  context_window?: number;
  context_window_estimated?: boolean;
  estimated_cost_usd?: number | null;
  budget_limits?: BudgetLimits;
}

export interface Folder {
  id: string;
  name: string;
  created_at?: number;
}

export type ToolStatus = "running" | "ok" | "fail" | "skipped";

export interface ToolCall {
  callId: string;
  name: string;
  args?: unknown;
  result?: string;
  status: ToolStatus;
  startedAt?: number;
  endedAt?: number;
  durationMs?: number;
  repeatFailure?: boolean;
  step?: number;
}

export interface TurnStep {
  id: string;
  step?: number;
  msgId?: string;
  reasoning: string;
  reasoningStreaming?: boolean;
  reasoningStartedAt?: number;
  reasoningDurationMs?: number;
  text: string;
  textStreaming?: boolean;
  hasToolCalls?: boolean;
  tools: ToolCall[];
  ts: number;
}

export interface ChatReference {
  id: string;
  kind: "document" | "vault";
  label: string;
  site?: string;
  entryKind?: string;
  accountMasked?: string;
  authorization?: string;
}

export interface ChatAttachment {
  id: string;
  kind: "image" | "file";
  name: string;
  mimeType: string;
  size: number;
  sandboxPath?: string;
  url: string;
  width?: number;
  height?: number;
  isText?: boolean;
}

export type HitlKind = "choice" | "multi_choice" | "confirm" | "input" | "otp" | "browser";

export interface HitlOption {
  value: string;
  label: string;
  description?: string;
  recommended?: boolean;
}

export interface HitlSpec {
  reason: string;
  note: string;
  at: number;
  title?: string;
  kind?: HitlKind;
  options?: HitlOption[];
  allowCustom?: boolean;
  allowSkip?: boolean;
  showBrowser?: boolean;
  placeholder?: string;
  submitLabel?: string;
  cancelLabel?: string;
  secret?: boolean;
  codeLength?: number;
  browserId?: string;
}

export interface HitlResumePayload {
  note?: string;
  action?: "submit" | "confirm" | "cancel" | "skip";
  selected?: string[];
  custom_text?: string;
}

export interface Turn {
  id: string;
  role: "user" | "assistant";
  text: string;
  reasoning: string;
  tools: ToolCall[];
  steps?: TurnStep[];
  references?: ChatReference[];
  attachments?: ChatAttachment[];
  steered?: boolean;
  steerPending?: boolean;
  steerId?: string;
  hitl?: HitlSpec;
  reference?: ReferenceRef;
  proposals?: { kind: "credential" | "document"; proposalId: string; title: string; site: string; revision?: number; contentHash?: string }[];
  status?: RunStatus;
  ts: number;
  streaming?: boolean;
}

export interface ReferenceRef {
  requestId: string;
  tool: string;
  target: string;
  label: string;
  kind: string;
  detail?: {
    entry_kind?: string;
    card_masked?: string;
    card_expiry?: string;
    card_brand?: string;
  };
}

export interface Prompt {
  id: string;
  run_id?: string;
  kind: string;
  title: string;
  site: string;
  summary: string;
  agent_label: string;
  status: string;
  created_at: number;
  content_hash?: string;
}

export interface BankCardInfo {
  masked_number: string;
  last4: string;
  expiry: string;
  brand?: string;
  has_cvv?: boolean;
}

export interface BankCardSecret {
  card_number: string;
  card_number_formatted: string;
  expiry: string;
  cvv: string;
}

export interface VaultEntry {
  id: string;
  site: string;
  kind: string;
  label: string;
  account: string;
  note: string;
  status: string;
  source: string;
  created_at: number;
  updated_at: number;
  last_used_at?: number;
  card_info?: BankCardInfo;
}

export interface DocEntry {
  id: string;
  site: string;
  title: string;
  summary: string;
  body_md: string;
  tags_json?: string;
  tags?: string[];
  version: number;
  confidence: string;
  source_run_id?: string;
  created_at: number;
  updated_at: number;
}

export interface MailAccount {
  email: string;
  kind: string;
  status: string;
  label?: string;
  last_error?: string;
}

export interface ProxyEntry {
  id: string;
  label: string;
  masked_value: string;
  protocol: string;
  status: string;
  last_exit_ip?: string;
  last_country?: string;
  last_latency_ms?: number;
}

export interface Provider {
  id: string;
  name: string;
  api_base: string;
  model: string;
  protocol: string;
  is_vision?: number | boolean;
  has_secret?: boolean;
  max_tokens?: number;
  context_window?: number;
  input_price_per_1m?: number;
  output_price_per_1m?: number;
}

export interface OverviewCounts {
  runs_active: number;
  runs_today: number;
  runs_total: number;
  pending_approvals: number;
  documents: number;
  vault_entries: number;
  vault_sites: number;
  app_version?: string;
  generated_at?: number;
}

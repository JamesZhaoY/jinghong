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

export type WorkflowPlanStepStatus = "pending" | "in_progress" | "completed" | "blocked" | "skipped";

export interface WorkflowPlanStep {
  id: string;
  title: string;
  status: WorkflowPlanStepStatus;
  dependsOn: string[];
  note: string;
  updatedAt: number;
}

export interface WorkflowPlan {
  goal: string;
  revision: number;
  source: "explicit" | "auto";
  steps: WorkflowPlanStep[];
  updatedAt: number;
}

export interface ToolPlanEdge {
  id: string;
  tool: string;
  dependsOn: string[];
  orderedAfter: string[];
  policy: string;
  resources: string[];
  wave: number;
}

export interface ToolPlanBatch {
  step: number;
  ts: number;
  edges: ToolPlanEdge[];
}

export interface TaskValidationCheck {
  name: string;
  passed: boolean;
  required: boolean;
  evidence: string;
  evidenceToolCallId: string;
  issue?: string;
}

export interface TaskValidationReport {
  goal: string;
  ok: boolean;
  passed: number;
  total: number;
  requiredTotal: number;
  requiredFailed: number;
  issue?: string;
  checks: TaskValidationCheck[];
  ts?: number;
}

export interface WorkflowStallInfo {
  scope: "tool" | "global";
  tool: string;
  toolStreak: number;
  globalStreak: number;
  recentKinds: string[];
  suggestedPivot: string;
  step?: number;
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

export interface ForkedFromInfo {
  run_id: string;
  title: string;
  round_index: number;
  total_rounds?: number;
  forked_at?: number;
  source_exists?: boolean;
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
  forked_from?: ForkedFromInfo;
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
  kind: "document" | "source" | "vault" | "mail" | "mail_tag" | "skill" | "run_file";
  label: string;
  site?: string;
  entryKind?: string;
  accountMasked?: string;
  authorization?: string;
  tags?: string[];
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
  unavailable?: boolean;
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
  manualTakeover?: boolean;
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
  proposals?: { kind: "credential" | "document" | "source_code"; proposalId: string; title: string; site: string; revision?: number; contentHash?: string }[];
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
    rule_id?: string;
    risk_level?: string;
    category?: string;
    risk_note?: string;
    target?: string;
    action_tool?: string;
    site?: string;
    filename?: string;
    language?: string;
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

export type EvidenceMode = "auto" | "index_first" | "deep" | "manual";

export interface EvidenceDocumentRef {
  id: string;
  title: string;
}

export interface EvidenceItem {
  evidence_id: string;
  tool?: string;
  kind?: string;
  chars?: number;
  sha256?: string;
  source_call_id?: string;
  created_at?: number;
  retained?: boolean;
  expires_at?: number | null;
  summary?: unknown;
  documents?: EvidenceDocumentRef[];
}

export interface EvidenceMemory {
  read_ids?: string[];
  recent_refs?: string[];
}

export interface EvidenceListResponse {
  items?: EvidenceItem[];
  total?: number;
  mode?: string;
  selected_ids?: string[];
  evidence_ids?: string[];
  memory?: EvidenceMemory;
}

export interface EvidenceContentResponse {
  content?: string;
  total_chars?: number;
  offset?: number;
  next_offset?: number | null;
  item?: EvidenceItem;
  documents?: EvidenceDocumentRef[];
}

export interface EvidenceCompareResponse {
  left: string;
  right: string;
  truncated?: boolean;
}

export interface DocEvidenceLink {
  run_id: string;
  evidence_id: string;
  tool?: string;
  created_at?: number;
}

export type DiagnosticStatus = "ok" | "error" | "cancelled" | "running";

export interface DiagnosticItem {
  id: string;
  run_id?: string;
  phase?: string;
  step?: number | string | null;
  provider?: string | null;
  model?: string | null;
  protocol?: string | null;
  status?: string;
  started_at?: number;
  duration_ms?: number;
  first_token_ms?: number | null;
  retries?: number;
  http_status?: number | null;
  error_kind?: string | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cached_tokens?: number | null;
  estimated_tokens?: number | boolean | null;
  cost_usd?: number | null;
}

export interface DiagnosticsOutcome {
  status?: string;
  error_kind?: string | null;
  persisted?: boolean | null;
  stop_code?: string | null;
  validation?: "passed" | "failed" | "not_run" | string | null;
}

export interface DiagnosticsResponse {
  items?: DiagnosticItem[];
  latest_by_phase?: DiagnosticItem[];
  persist_pending?: boolean;
  total?: number;
  outcome?: DiagnosticsOutcome | null;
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
  is_utility?: number | boolean;
  is_judge?: number | boolean;
  has_secret?: boolean;
  max_tokens?: number;
  context_window?: number;
  resolved_context_window?: number;
  context_window_estimated?: boolean;
  input_price_per_1m?: number;
  output_price_per_1m?: number;
}

export interface OverviewCounts {
  runs_active: number;
  runs_today: number;
  runs_total: number;
  pending_approvals: number;
  documents: number;
  source_scripts?: number;
  vault_entries: number;
  vault_sites: number;
  app_version?: string;
  generated_at?: number;
}

export interface SourceParamSpec {
  name: string;
  label: string;
  source: "argparse" | "click" | "typer" | "env" | "annotation" | string;
  kind: "flag" | "positional" | "env" | string;
  cli_flag: string;
  env_var: string;
  type: "string" | "int" | "float" | "bool" | "choice" | "secret" | string;
  required: boolean;
  default: string | number | boolean | (string | number)[] | null;
  choices: string[];
  help: string;
  action?: string;
  false_flag?: string;
  nargs?: string;
  multiple?: boolean;
  system_hint?: "proxy" | "mail" | "" | string;
}

export interface SourceParamsSchema {
  language: string;
  executable: boolean;
  params: SourceParamSpec[];
  runtime_hints: {
    uses_jinghong_runtime?: boolean;
    uses_proxy?: boolean;
    uses_mail?: boolean;
    uses_vault_read?: boolean;
    uses_vault_save?: boolean;
    uses_output_emit?: boolean;
  };
  syntax_error?: string;
}

export interface SourceScript {
  id: string;
  site: string;
  title: string;
  filename: string;
  language: string;
  description: string;
  code?: string;
  tags: string[];
  default_use_proxy: boolean;
  default_proxy_region: string;
  default_use_mail: boolean;
  default_mail_provider: string;
  default_mail_domain: string;
  schedule_enabled?: boolean;
  schedule_interval_min?: number;
  schedule_params?: Record<string, unknown>;
  last_scheduled_at?: number;
  next_run_at?: number;
  version: number;
  source_run_id?: string;
  last_run_at?: number;
  last_run_status?: string;
  created_at: number;
  updated_at: number;
  code_lines?: number;
  code_bytes?: number;
  params_count?: number;
  executable?: boolean;
  runtime_hints?: SourceParamsSchema["runtime_hints"];
  params_schema?: SourceParamsSchema;
}

export interface SourceRevision {
  id: string;
  source_id: string;
  version: number;
  title: string;
  filename: string;
  language: string;
  description: string;
  code?: string;
  code_chars?: number;
  reason: string;
  created_at: number;
}

export interface SourceExecution {
  id: string;
  source_id: string;
  source_title?: string;
  filename?: string;
  status: "running" | "succeeded" | "failed" | "stopped" | "timeout" | string;
  trigger_kind?: "manual" | "schedule" | string;
  params?: Record<string, unknown>;
  extra_args?: string[];
  use_proxy?: boolean;
  proxy_region?: string;
  proxy_exit_ip?: string;
  proxy_country?: string;
  use_mail?: boolean;
  mail_provider?: string;
  mail_domain?: string;
  outputs_count?: number;
  outputs?: Record<string, unknown>[];
  saved_credentials_count?: number;
  exit_code?: number | null;
  log_text?: string;
  log_seq?: number;
  error_message?: string;
  started_at: number;
  ended_at?: number;
  duration_ms?: number;
}

export interface SiteResourceStat {
  kind: "proxy" | "mail" | string;
  resource_key: string;
  site: string;
  ok_count: number;
  fail_count: number;
  consecutive_fails: number;
  cooling: boolean;
  cooldown_until: number;
  last_status: string;
  last_reason: string;
  updated_at: number;
}

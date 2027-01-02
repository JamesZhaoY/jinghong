import { tr } from "@/i18n";
import { isToolResultFailure } from "@/chat/toolMeta";
import type {
  ChatAttachment,
  ChatReference,
  HitlKind,
  HitlOption,
  HitlSpec,
  ReferenceRef,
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
import type {
  BatchCaseProgress,
  BatchProgressState,
  ContextCompactionInfo,
  HistoryWindow,
  RawHistoryWindow,
  RawRunToolSummary,
  RunToolSummary,
  SiteMemoryDoc,
  TaskCheckpoint,
} from "./types";

export function nowTs() {
  return Date.now() / 1000;
}

export function readEventSeq(ev: any): number {
  const raw = ev?.event_seq;
  if (typeof raw === "number" && Number.isInteger(raw) && raw > 0) return raw;
  return 0;
}

export function eventKeyOf(runId: string, ev: any): string {
  const seq = readEventSeq(ev);
  if (seq > 0) {
    return `${runId}|seq|${seq}|${String(ev?.kind ?? "")}`;
  }
  return [
    runId,
    ev?.kind,
    ev?.ts ?? 0,
    ev?.msg_id ?? "",
    ev?.step ?? "",
    ev?.request_id ?? "",
    ev?.tool_call_id ?? ev?.call_id,
    ev?.proposal_id,
    ev?.steer_id,
    ev?.browser_id ?? "",
    ev?.seq ?? "",
    ev?.kind === "browser_action" ? `${ev?.action ?? ""}:${ev?.active === false ? 0 : 1}` : "",
    ev?.kind === "batch_progress" ? (ev?.completed ?? "") : "",
    ev?.id,
  ].join("|");
}

export function parseBatchCase(raw: unknown): BatchCaseProgress | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const item = raw as Record<string, unknown>;
  const idx = Number(item.index);
  if (!Number.isFinite(idx)) return undefined;
  const exitCodeRaw = item.exit_code;
  const exitCode = typeof exitCodeRaw === "number" && Number.isFinite(exitCodeRaw) ? exitCodeRaw : undefined;
  return {
    index: idx,
    ok: Boolean(item.ok),
    ...(item.proxy_ip ? { proxy_ip: String(item.proxy_ip) } : {}),
    ...(item.proxy_country ? { proxy_country: String(item.proxy_country) } : {}),
    ...(item.mail_status ? { mail_status: String(item.mail_status) } : {}),
    ...(exitCode !== undefined ? { exit_code: exitCode } : {}),
    ...(item.error ? { error: String(item.error) } : {}),
  };
}

export function mergeBatchProgressEvent(
  prevMap: Record<string, BatchProgressState> | undefined,
  ev: Record<string, unknown>,
  fallbackTs = 0,
): Record<string, BatchProgressState> | undefined {
  const toolCallId = String(ev.tool_call_id ?? ev.call_id ?? "").trim();
  if (!toolCallId) return prevMap;
  const prev = prevMap?.[toolCallId];
  const total = Math.max(0, Number(ev.total ?? prev?.total ?? 0) || 0);
  const completed = Math.max(0, Number(ev.completed ?? prev?.completed ?? 0) || 0);
  const succeeded = Math.max(0, Number(ev.succeeded ?? prev?.succeeded ?? 0) || 0);
  const failed = Math.max(0, Number(ev.failed ?? prev?.failed ?? 0) || 0);
  const latestCase = parseBatchCase(ev.latest_case);
  const prevCases = prev?.cases ?? [];
  let nextCases = prevCases;
  if (latestCase) {
    const idx = prevCases.findIndex((c) => c.index === latestCase.index);
    if (idx >= 0) {
      nextCases = prevCases.slice();
      nextCases[idx] = latestCase;
    } else {
      nextCases = [...prevCases, latestCase].sort((a, b) => a.index - b.index).slice(-200);
    }
  }
  return {
    ...(prevMap ?? {}),
    [toolCallId]: {
      toolCallId,
      completed,
      succeeded,
      failed,
      total,
      latestCase: latestCase ?? prev?.latestCase,
      cases: nextCases,
      updatedAt: Number(ev.ts ?? fallbackTs) || fallbackTs,
    },
  };
}

export function normalizeToolSummary(raw: RawRunToolSummary | undefined): RunToolSummary | undefined {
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

export function normalizeHistoryWindow(
  raw: RawHistoryWindow | undefined,
  msgCount: number,
  roundCount: number,
  toolCount: number,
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

export function appendCheckpoint(list: TaskCheckpoint[], next: TaskCheckpoint): TaskCheckpoint[] {
  const idx = list.findIndex(
    (item) =>
      (next.savedAt > 0 && item.savedAt === next.savedAt) ||
      (item.label === next.label && item.nextAction === next.nextAction && item.completed.length === next.completed.length),
  );
  if (idx >= 0) {
    const copy = list.slice();
    copy[idx] = next;
    return copy;
  }
  return [...list, next];
}

export function readCheckpoint(value: unknown): TaskCheckpoint | null {
  if (!value || typeof value !== "object") return null;
  const checkpoint = value as Record<string, unknown>;
  const text = (entry: unknown) => (typeof entry === "string" ? entry.trim() : "");
  const items = (entries: unknown) => (Array.isArray(entries) ? entries.map(text).filter(Boolean) : []);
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

export function readWorkflowPlan(value: unknown): WorkflowPlan | null {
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

export function isFresherWorkflowPlan(candidate: WorkflowPlan, current: WorkflowPlan | null): boolean {
  if (!current) return true;
  if (candidate.revision !== current.revision) return candidate.revision > current.revision;
  return candidate.updatedAt > current.updatedAt;
}

export function readToolPlanBatch(ev: Record<string, unknown>): ToolPlanBatch | null {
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

const MAX_TOOL_PLAN_BATCHES = 80;

export function appendToolPlanBatch(list: ToolPlanBatch[], next: ToolPlanBatch): ToolPlanBatch[] {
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

export function readValidationReport(value: unknown, ts = 0): TaskValidationReport | null {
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

export const STALL_BOOKKEEPING_TOOLS = new Set([
  "task_plan",
  "task_checkpoint",
  "task_validate",
  "result_read",
]);

export function shouldClearStallOnToolOk(toolName: string, stall: WorkflowStallInfo | null): boolean {
  if (!stall) return false;
  if (!STALL_BOOKKEEPING_TOOLS.has(toolName)) return true;
  return stall.scope === "tool" && stall.tool === toolName;
}

export function readWorkflowStall(ev: Record<string, unknown>): WorkflowStallInfo | null {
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

export function resolveToolEndStatus(ev: Record<string, unknown>, rawResult: string): ToolCall["status"] {
  if (ev.skipped) return "skipped";
  if (ev.repeat_failure || ev.ok === false || (ev.ok !== true && isToolResultFailure(rawResult, ev.error))) {
    return "fail";
  }
  return "ok";
}

export function readReferenceRequest(ev: Record<string, unknown>): ReferenceRef {
  const rawDetail = ev.detail && typeof ev.detail === "object" ? (ev.detail as ReferenceRef["detail"]) : undefined;
  return {
    requestId: String(ev.request_id || ""),
    tool: String(ev.tool || ""),
    target: String(ev.target || ""),
    label: String(ev.label || ""),
    kind: String(
      ev.target_kind ||
        (ev.tool === "vault_reference" || ev.tool === "vault_totp_code" || ev.tool === "vault_card_cvv"
          ? "vault"
          : ev.tool === "source_reference"
            ? "source"
            : "document"),
    ),
    ...(rawDetail ? { detail: rawDetail } : {}),
  };
}

export function stripOperatorNote(text: string) {
  let cut = text.length;
  for (const marker of ["\n\n[操作员手动引用]", "\n\n[来源任务文件引用]", "\n\n[用户上传附件]"]) {
    const at = text.indexOf(marker);
    if (at >= 0 && at < cut) cut = at;
  }
  return cut < text.length ? text.slice(0, cut) : text;
}

export function normalizeOneChatAttachment(raw: unknown): ChatAttachment | null {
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
    ...(item.unavailable !== undefined ? { unavailable: Boolean(item.unavailable) } : {}),
  };
}

export function mergeChatAttachments(
  existing: ChatAttachment[] | undefined,
  incoming: ChatAttachment[],
): ChatAttachment[] {
  const out = existing ? [...existing] : [];
  const seenIds = new Set(out.map((item) => item.id));
  for (const item of incoming) {
    if (!seenIds.has(item.id)) {
      seenIds.add(item.id);
      out.push(item);
    }
  }
  return out;
}

export function normalizeChatAttachments(raw: unknown): ChatAttachment[] {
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

export function normalizeStopCode(raw: unknown): StopReasonCode | undefined {
  if (typeof raw !== "string") return undefined;
  const clean = raw.trim().toLowerCase() as StopReasonCode;
  return VALID_STOP_CODES.has(clean) ? clean : undefined;
}

export function defaultStopReasonForStatus(status: RunStatus): StopReasonInfo | null {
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

export function mergeStopReason(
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

export function normalizeHitlSpec(ev: Record<string, unknown>, fallbackTs = 0): HitlSpec {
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
    ...(ev.manual_takeover ? { manualTakeover: true } : {}),
  };
}

const STEER_PREFIX = "[操作员运行中插话纠偏]";
export function stripSteerPrefix(text: string): { text: string; steered: boolean } {
  if (text.startsWith(STEER_PREFIX)) {
    return { text: text.slice(STEER_PREFIX.length).trimStart(), steered: true };
  }
  return { text, steered: false };
}

export function maskAccountDisplay(raw: string): string {
  const s = raw.trim();
  if (!s) return "";
  if (s.includes("...") || s.includes("***")) return s;
  if (s.length <= 8) return `${s.slice(0, 2)}***`;
  return `${s.slice(0, 6)}...${s.slice(-4)}`;
}

export function normalizeOneChatReference(raw: unknown): ChatReference | null {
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
  )
    .trim()
    .toLowerCase();
  const kind: ChatReference["kind"] =
    rawKind === "skill"
      ? "skill"
      : rawKind === "run_file"
        ? "run_file"
        : rawKind === "source" || (!rawKind && id.startsWith("src_"))
          ? "source"
          : rawKind === "vault" || (!rawKind && /^(?:vault_|cred_)/.test(id))
            ? "vault"
            : rawKind === "mail" || (!rawKind && id.includes("@"))
              ? "mail"
              : rawKind === "mail_tag" || (!rawKind && id.startsWith("mtag_"))
                ? "mail_tag"
                : "document";
  const label = (typeof item.label === "string" ? item.label.trim() : "") || id;
  const site = typeof item.site === "string" ? item.site.trim() : "";
  const entryKind =
    typeof item.entry_kind === "string"
      ? item.entry_kind.trim()
      : typeof item.entryKind === "string"
        ? item.entryKind.trim()
        : "";
  const accountMasked =
    typeof item.account_masked === "string"
      ? item.account_masked.trim()
      : typeof item.accountMasked === "string"
        ? item.accountMasked.trim()
        : "";
  const authorization = typeof item.authorization === "string" ? item.authorization.trim() : "";
  const tags = Array.isArray(item.tags)
    ? item.tags.map((t) => String(t ?? "").trim()).filter(Boolean)
    : [];
  return {
    id,
    kind,
    label,
    ...(site ? { site } : {}),
    ...(entryKind ? { entryKind } : {}),
    ...(accountMasked ? { accountMasked } : {}),
    ...(authorization ? { authorization } : {}),
    ...(tags.length ? { tags } : {}),
  };
}

export function normalizeChatReferences(raw: unknown): ChatReference[] {
  if (!Array.isArray(raw)) return [];
  return mergeChatReferences(
    undefined,
    raw.map(normalizeOneChatReference).filter((x): x is ChatReference => x !== null),
  );
}

export function extractSkillReference(ev: Record<string, any> | null | undefined): ChatReference[] {
  if (!ev || typeof ev !== "object") return [];
  const extracted: ChatReference[] = [];
  if (Array.isArray(ev.skills)) {
    for (const item of ev.skills) {
      if (!item || typeof item !== "object") continue;
      const id = typeof item.id === "string" ? item.id.trim() : "";
      if (!id) continue;
      const name = typeof item.name === "string" ? item.name.trim() : "";
      const ver = Number(item.version ?? 0);
      extracted.push({
        id,
        kind: "skill",
        label: name || id,
        ...(Number.isFinite(ver) && ver > 0 ? { site: `v${Math.trunc(ver)}` } : {}),
      });
    }
  }
  const id = typeof ev.skill_id === "string" ? ev.skill_id.trim() : "";
  if (id) {
    const name = typeof ev.skill_name === "string" ? ev.skill_name.trim() : "";
    const ver = Number(ev.skill_version ?? 0);
    extracted.push({
      id,
      kind: "skill",
      label: name || id,
      ...(Number.isFinite(ver) && ver > 0 ? { site: `v${Math.trunc(ver)}` } : {}),
    });
  }
  return mergeChatReferences(undefined, extracted);
}

export function parseOperatorReferences(text: string): ChatReference[] {
  const at = text.indexOf("\n\n[操作员手动引用]");
  if (at < 0) return [];
  const block = text.slice(at);
  const refs: ChatReference[] = [];
  for (const line of block.split(/\r?\n/)) {
    const match = /^\s*-\s*(document|source|vault|mail_tag|mail|run_file)\s*:\s*([^\s(]+)/i.exec(line);
    if (!match) continue;
    const rawKind = match[1].toLowerCase();
    const kind: ChatReference["kind"] =
      rawKind === "vault"
        ? "vault"
        : rawKind === "source"
          ? "source"
          : rawKind === "mail"
            ? "mail"
            : rawKind === "mail_tag"
              ? "mail_tag"
              : rawKind === "run_file"
                ? "run_file"
                : "document";
    const id = match[2].trim();
    if (!id) continue;
    const label = kind === "run_file" ? id.split("/").pop() || id : id;
    refs.push({ id, kind, label });
  }
  return mergeChatReferences(undefined, refs);
}

export function mergeChatReferences(
  existing: ChatReference[] | undefined,
  incoming: ChatReference[],
): ChatReference[] {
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
        label: cur.label && cur.label !== cur.id ? cur.label : item.label || cur.label,
        site: cur.site || item.site,
        entryKind: cur.entryKind || item.entryKind,
        accountMasked: cur.accountMasked || item.accountMasked,
        authorization: cur.authorization || item.authorization,
        ...(cur.tags?.length || item.tags?.length ? { tags: cur.tags?.length ? cur.tags : item.tags } : {}),
      };
    }
  }
  return out;
}

export function extractToolReference(toolName: string, rawResult: string): ChatReference | null {
  if (
    (toolName !== "document_reference" &&
      toolName !== "source_reference" &&
      toolName !== "vault_reference" &&
      toolName !== "vault_totp_code" &&
      toolName !== "vault_card_cvv") ||
    !rawResult
  ) {
    return null;
  }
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
    if (toolName === "source_reference") {
      const id = String(parsed.source_id || "").trim();
      if (!id) return null;
      const site = String(parsed.site || "").trim() || String(parsed.filename || "").trim();
      const label = String(parsed.title || "").trim() || String(parsed.filename || "").trim() || id;
      const authorization = String(parsed.authorization || "").trim();
      return {
        id,
        kind: "source",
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

export function lastAssistant(turns: Turn[]) {
  for (let i = turns.length - 1; i >= 0; i -= 1) if (turns[i].role === "assistant") return turns[i];
  return null;
}

export function cloneLastAssistant(turns: Turn[]): Turn | null {
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    if (turns[i].role === "assistant") {
      turns[i] = { ...turns[i] };
      return turns[i];
    }
  }
  return null;
}

export function currentAssistant(turns: Turn[], ts: number, id?: string) {
  const last = turns[turns.length - 1];
  if (last?.role === "assistant") return last;
  const turn: Turn = {
    id: `a_${id || turns.length}`,
    role: "assistant",
    text: "",
    reasoning: "",
    tools: [],
    steps: [],
    ts,
  };
  turns.push(turn);
  return turn;
}

export function cloneStep(step: TurnStep): TurnStep {
  return { ...step, tools: step.tools.slice() };
}

export function stopStepsStreaming(turn: Turn, now = nowTs()): TurnStep[] {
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

export function syncTurnDerived(turn: Turn) {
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

export function ensureStepForEvent(
  turn: Turn,
  ev: any,
  opts: { createNew?: boolean; callId?: string } = {},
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

export function readContextCompaction(raw: unknown): ContextCompactionInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const summary = String(r.summary ?? "").trim();
  const coveredMessages = Math.max(0, Number(r.covered_message_count ?? r.coveredMessages ?? 0) || 0);
  if (!summary && coveredMessages <= 0) return null;
  const rawTrigger = String(r.trigger ?? "auto");
  const trigger: ContextCompactionInfo["trigger"] =
    rawTrigger === "manual" || rawTrigger === "overflow_recovery" ? rawTrigger : "auto";
  return {
    summary,
    coveredMessages,
    compactedTurns: Math.max(0, Number(r.compacted_turns ?? r.compactedTurns ?? 0) || 0),
    preTokens: Math.max(0, Number(r.pre_tokens ?? r.preTokens ?? 0) || 0),
    postTokens: Math.max(0, Number(r.post_tokens ?? r.postTokens ?? 0) || 0),
    trigger,
    compactionCount: Math.max(1, Number(r.compaction_count ?? r.compactionCount ?? 1) || 1),
    usedLlm: r.used_llm !== undefined ? Boolean(r.used_llm) : r.usedLlm !== undefined ? Boolean(r.usedLlm) : true,
    compactedAt: Number(r.compacted_at ?? r.compactedAt ?? r.ts ?? 0) || 0,
  };
}

export function isFresherCompaction(
  next: ContextCompactionInfo,
  cur: ContextCompactionInfo | null | undefined,
): boolean {
  if (!cur) return true;
  if (next.compactionCount !== cur.compactionCount) {
    return next.compactionCount > cur.compactionCount;
  }
  if (next.coveredMessages !== cur.coveredMessages) {
    return next.coveredMessages > cur.coveredMessages;
  }
  return next.compactedAt > cur.compactedAt;
}

export function readSiteMemories(raw: unknown): SiteMemoryDoc[] {
  if (!raw || typeof raw !== "object") return [];
  const r = raw as Record<string, unknown>;
  const docs = Array.isArray(r.documents) ? r.documents : [];
  const out: SiteMemoryDoc[] = [];
  for (const item of docs) {
    if (!item || typeof item !== "object") continue;
    const d = item as Record<string, unknown>;
    const id = String(d.id ?? "").trim();
    const title = String(d.title ?? "").trim();
    const site = String(d.site ?? "").trim();
    if (!id || !title) continue;
    out.push({
      id,
      site,
      title,
      ...(d.confidence ? { confidence: String(d.confidence).trim() } : {}),
    });
  }
  return out;
}

export function mergeSiteMemories(cur: SiteMemoryDoc[], incoming: SiteMemoryDoc[]): SiteMemoryDoc[] {
  if (!incoming.length) return cur;
  if (!cur.length) return incoming.slice(0, 12);
  const seenIds = new Set(cur.map((d) => d.id));
  let added = false;
  const next = cur.slice();
  for (const doc of incoming) {
    if (seenIds.has(doc.id)) continue;
    seenIds.add(doc.id);
    next.push(doc);
    added = true;
  }
  return added ? next.slice(0, 12) : cur;
}

import type { DiagnosticItem, DiagnosticsOutcome } from "@/lib/types";

export type DiagnosticCategory = "model" | "tool" | "validation" | "persist" | "human" | "other";
export type PhaseState = "ok" | "error" | "cancelled" | "running" | "none" | "waiting";
export type DiagnosticStatusKind = "ok" | "error" | "cancelled" | "running" | "unknown";

export interface CategoryStatus {
  category: DiagnosticCategory;
  state: PhaseState;
  total: number;
  ok: number;
  failed: number;
  cancelled: number;
  running: number;
  latest?: DiagnosticItem;
}

export interface DiagnosticsSummary {
  count: number;
  ok: number;
  error: number;
  cancelled: number;
  running: number;
  durationMs: number;
  firstTokenAvgMs: number | null;
  retries: number;
  promptTokens: number;
  completionTokens: number;
  cachedTokens: number;
  estimatedTokens: number;
  usageEstimated: boolean;
  totalTokens: number;
  costUsd: number | null;
  errorKinds: Array<{ kind: string; count: number }>;
}

export interface RunStatusInput {
  status?: string;
  stopReasonCode?: string;
  validationOk?: boolean | null;
  validationPassed?: number;
  validationTotal?: number;
  toolCounts?: { ok: number; fail: number; running: number; skipped: number };
  outcome?: DiagnosticsOutcome | null;
}

function nonNeg(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

export function normalizeDiagnosticStatus(value: unknown): DiagnosticStatusKind {
  const raw = String(value ?? "").trim().toLowerCase();
  if (raw === "ok" || raw === "success" || raw === "completed") return "ok";
  if (raw === "error" || raw === "failed" || raw === "failure") return "error";
  if (raw === "cancelled" || raw === "canceled" || raw === "stopped") return "cancelled";
  if (raw === "running" || raw === "pending" || raw === "started") return "running";
  return "unknown";
}

export function categorizeDiagnosticPhase(phase: unknown, errorKind?: unknown): DiagnosticCategory {
  const classify = (raw: string): DiagnosticCategory => {
    if (!raw) return "other";
    if (/(human|hitl|wait|approval|confirm|user[_-]?(?:stop|cancel)|manual[_-]?stop|人工|用户)/.test(raw)) {
      return "human";
    }
    if (/(persist|storage|save|checkpoint|sqlite|database|\bdb\b|持久|落盘)/.test(raw)) return "persist";
    if (/(valid|verify|accept|check|验收|校验)/.test(raw)) return "validation";
    if (/(tool|function|action|browser|sandbox|script|工具)/.test(raw)) return "tool";
    if (/(model|llm|chat|generate|completion|stream|plan|title|compact|vision|summary|utility|probe|execute|observe|act|模型)/.test(raw)) {
      return "model";
    }
    return "other";
  };
  const byPhase = classify(String(phase ?? "").trim().toLowerCase());
  if (byPhase !== "other") return byPhase;
  return classify(String(errorKind ?? "").trim().toLowerCase());
}

export function diagnosticCategory(item: DiagnosticItem): DiagnosticCategory {
  const kind = String(item.error_kind ?? "").trim().toLowerCase();
  if (/(user[_-]?(?:stop|cancel)|manual[_-]?stop)/.test(kind)) return "human";
  return categorizeDiagnosticPhase(item.phase, item.error_kind);
}

export function summarizeDiagnostics(items: DiagnosticItem[]): DiagnosticsSummary {
  const summary: DiagnosticsSummary = {
    count: items.length,
    ok: 0,
    error: 0,
    cancelled: 0,
    running: 0,
    durationMs: 0,
    firstTokenAvgMs: null,
    retries: 0,
    promptTokens: 0,
    completionTokens: 0,
    cachedTokens: 0,
    estimatedTokens: 0,
    usageEstimated: false,
    totalTokens: 0,
    costUsd: null,
    errorKinds: [],
  };
  let firstTokenSum = 0;
  let firstTokenCount = 0;
  let costSum = 0;
  let costKnown = false;
  const errorMap = new Map<string, number>();

  for (const item of items) {
    const status = normalizeDiagnosticStatus(item.status);
    if (status === "ok") summary.ok += 1;
    else if (status === "error") summary.error += 1;
    else if (status === "cancelled") summary.cancelled += 1;
    else if (status === "running") summary.running += 1;

    summary.durationMs += nonNeg(item.duration_ms);
    summary.retries += nonNeg(item.retries);
    summary.promptTokens += nonNeg(item.prompt_tokens);
    summary.completionTokens += nonNeg(item.completion_tokens);
    summary.cachedTokens += nonNeg(item.cached_tokens);

    if (typeof item.estimated_tokens === "boolean") {
      if (item.estimated_tokens) summary.usageEstimated = true;
    } else if (typeof item.estimated_tokens === "number" && Number.isFinite(item.estimated_tokens) && item.estimated_tokens > 0) {
      summary.estimatedTokens += item.estimated_tokens;
    }

    const firstToken = item.first_token_ms;
    if (firstToken != null && Number.isFinite(Number(firstToken)) && Number(firstToken) >= 0) {
      firstTokenSum += Number(firstToken);
      firstTokenCount += 1;
    }

    if (item.cost_usd != null && Number.isFinite(Number(item.cost_usd)) && Number(item.cost_usd) >= 0) {
      costSum += Number(item.cost_usd);
      costKnown = true;
    }

    const kind = String(item.error_kind ?? "").trim();
    if (kind && status === "error") {
      errorMap.set(kind, (errorMap.get(kind) ?? 0) + 1);
    }
  }

  summary.firstTokenAvgMs = firstTokenCount > 0 ? Math.round(firstTokenSum / firstTokenCount) : null;
  summary.totalTokens = summary.promptTokens + summary.completionTokens || summary.estimatedTokens;
  summary.costUsd = costKnown ? costSum : null;
  summary.errorKinds = Array.from(errorMap.entries())
    .map(([kind, count]) => ({ kind, count }))
    .sort((a, b) => b.count - a.count || a.kind.localeCompare(b.kind));
  return summary;
}

function emptyCategory(category: DiagnosticCategory): CategoryStatus {
  return { category, state: "none", total: 0, ok: 0, failed: 0, cancelled: 0, running: 0 };
}

function itemTimestamp(item: DiagnosticItem): number {
  const ts = Number(item.started_at);
  return Number.isFinite(ts) ? ts : 0;
}

function pickLatest(items: DiagnosticItem[]): DiagnosticItem | undefined {
  if (!items.length) return undefined;
  return items.reduce((latest, current) =>
    itemTimestamp(current) > itemTimestamp(latest) ? current : latest,
  );
}

export function summarizeCategory(items: DiagnosticItem[], category: DiagnosticCategory): CategoryStatus {
  const matching = items.filter((item) => diagnosticCategory(item) === category);
  const out = emptyCategory(category);
  out.total = matching.length;
  for (const item of matching) {
    const status = normalizeDiagnosticStatus(item.status);
    if (status === "ok") out.ok += 1;
    else if (status === "error") out.failed += 1;
    else if (status === "cancelled") out.cancelled += 1;
    else if (status === "running") out.running += 1;
  }
  out.latest = pickLatest(matching);
  const latest = normalizeDiagnosticStatus(out.latest?.status);
  out.state = latest === "unknown" ? "none" : latest;
  return out;
}

export function buildRunStatusMatrix(
  items: DiagnosticItem[],
  input: RunStatusInput = {},
): Record<"model" | "tool" | "validation" | "persist" | "human", CategoryStatus> {
  const model = summarizeCategory(items, "model");
  let tool = summarizeCategory(items, "tool");
  if (input.toolCounts) {
    const counts = input.toolCounts;
    const sliceTotal = counts.ok + counts.fail + counts.running + counts.skipped;
    if (sliceTotal > 0) {
      const mergedRunning = Math.max(tool.running, counts.running);
      const mergedFailed = Math.max(tool.failed, counts.fail);
      const mergedOk = Math.max(tool.ok, counts.ok);
      tool = {
        ...tool,
        state:
          mergedRunning > 0
            ? "running"
            : mergedFailed > 0
              ? "error"
              : mergedOk > 0
                ? "ok"
                : "none",
        total: Math.max(tool.total, sliceTotal),
        ok: mergedOk,
        failed: mergedFailed,
        running: mergedRunning,
      };
    }
  }

  let validation = summarizeCategory(items, "validation");
  if (input.validationOk === true || input.validationOk === false) {
    validation = {
      ...validation,
      state: input.validationOk ? "ok" : "error",
      total: Math.max(validation.total, Math.max(1, input.validationTotal ?? 0)),
      ok: input.validationOk ? Math.max(validation.ok, input.validationPassed ?? 0) : validation.ok,
      failed: input.validationOk ? validation.failed : Math.max(validation.failed, 1),
    };
  }

  const outcome = input.outcome ?? null;
  const outcomeValidation = String(outcome?.validation ?? "").trim().toLowerCase();
  if (outcomeValidation === "passed") {
    const passedTotal = Math.max(validation.total, validation.ok + validation.failed, 1);
    validation = {
      ...validation,
      state: "ok",
      total: passedTotal,
      ok: passedTotal,
      failed: 0,
    };
  } else if (outcomeValidation === "failed") {
    validation = {
      ...validation,
      state: "error",
      failed: Math.max(validation.failed, 1),
      total: Math.max(validation.total, 1),
    };
  } else if (outcomeValidation === "not_run") {
    validation = emptyCategory("validation");
  } else if (
    input.status === "validation_failed" ||
    String(outcome?.error_kind ?? "").trim().toLowerCase() === "validation"
  ) {
    validation = {
      ...validation,
      state: "error",
      failed: Math.max(validation.failed, 1),
      total: Math.max(validation.total, 1),
    };
  }

  let persist = summarizeCategory(items, "persist");
  if (outcome && typeof outcome.persisted === "boolean") {
    persist = {
      ...persist,
      state: outcome.persisted ? "ok" : "error",
      total: Math.max(persist.total, 1),
      ok: outcome.persisted ? Math.max(persist.ok, 1) : persist.ok,
      failed: outcome.persisted ? persist.failed : Math.max(persist.failed, 1),
    };
  } else if (String(outcome?.error_kind ?? "").trim().toLowerCase() === "persist") {
    persist = {
      ...persist,
      state: "error",
      total: Math.max(persist.total, 1),
      failed: Math.max(persist.failed, 1),
    };
  }

  let human = summarizeCategory(items, "human");
  const runStatus = String(input.status ?? "").trim();
  const stopCode = String(input.stopReasonCode ?? outcome?.stop_code ?? "").trim();
  if (runStatus === "waiting_for_human" || String(outcome?.status ?? "").trim() === "waiting_for_human") {
    human = { ...human, state: "waiting" };
  } else if (stopCode === "user_stopped") {
    human = {
      ...human,
      state: "cancelled",
      cancelled: Math.max(human.cancelled, 1),
      total: Math.max(human.total, 1),
    };
  }

  return { model, tool, validation, persist, human };
}

export function formatCostUsd(value: unknown): string {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n === 0) return "$0.0000";
  if (n < 0.0001) return `$${n.toFixed(6)}`;
  return `$${n.toFixed(4)}`;
}

export function formatDiagnosticTokens(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n < 1000) return String(Math.round(n));
  if (n < 1_000_000) return `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  BarChart3,
  ChevronDown,
  ChevronRight,
  Coins,
  Cpu,
  Database,
  GitBranch,
  Globe,
  Plus,
  RefreshCw,
  Save,
  ShieldAlert,
  Trash2,
} from "lucide-react";
import { cn } from "@/components/ui/cn";
import {
  Button,
  EmptyState,
  IconButton,
  Input,
  Pill,
  Segment,
  Select,
  Switch,
  type SelectOption,
} from "@/components/ui/primitives";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { toast } from "@/stores/toast";
import {
  formatCostUsd,
  formatPercent,
  formatTokenCount,
  loadLlmPricing,
  loadLlmRouting,
  loadLlmUsageSummary,
  loadLlmUsageTimeseries,
  saveLlmPricing,
  saveLlmRouting,
  type AuxLlmRoleKey,
  type LlmProviderSummary,
  type LlmRoutingConfig,
  type LlmUsageSummary,
  type LlmUsageTimeseriesPoint,
  type ModelPricingEntry,
  type RouteTarget,
} from "./llmAnalyticsApi";

type RangeOption = "7" | "30" | "90";
type ChartMetric = "cost" | "tokens";

interface EditablePricingRow {
  key: string;
  model_pattern: string;
  input_per_1m: string;
  output_per_1m: string;
  cached_input_per_1m: string;
}

const DEFAULT_ROUTING: LlmRoutingConfig = {
  fallback_enabled: false,
  max_fallbacks: 2,
  fallback_chain: [],
  role_routes: {
    compact: null,
    subagent: null,
    summary: null,
  },
};

const AUX_ROLES: Array<{
  key: AuxLlmRoleKey;
  title: () => string;
  desc: () => string;
}> = [
  {
    key: "compact",
    title: () => bilingual("长上下文压缩 (compact)", "Context Compaction (compact)"),
    desc: () =>
      bilingual(
        "用于对话历史压缩与摘要，推荐配置高性价比快速模型",
        "Compresses long conversation histories; fast low-cost models work best",
      ),
  },
  {
    key: "subagent",
    title: () => bilingual("子代理探索 (subagent)", "Subagent Exploration (subagent)"),
    desc: () =>
      bilingual(
        "用于并行信息检索、源码分析等委派子任务",
        "Handles delegated research, exploration, and analysis subtasks",
      ),
  },
  {
    key: "summary",
    title: () => bilingual("标题与摘要 (summary)", "Titles & Summaries (summary)"),
    desc: () =>
      bilingual(
        "用于自动生成会话标题与轻量级阶段总结",
        "Generates session titles and concise progress summaries",
      ),
  },
];

const MAX_FALLBACK_ITEMS = 8;

function makeRowKey(prefix: string): string {
  return `${prefix}_${Math.random().toString(36).slice(2, 9)}`;
}

function modelsForProvider(provider: LlmProviderSummary | undefined, currentModel?: string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  const push = (m?: string) => {
    const clean = String(m ?? "").trim();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      out.push(clean);
    }
  };
  if (provider) {
    if (Array.isArray(provider.models)) {
      for (const m of provider.models) push(m);
    }
    push(provider.model);
  }
  push(currentModel);
  return out;
}

function roleLabel(role: string): string {
  if (role === "primary") return bilingual("主对话", "Primary");
  if (role === "compact") return bilingual("长上下文压缩", "Compact");
  if (role === "subagent") return bilingual("子代理", "Subagent");
  if (role === "summary") return bilingual("标题与摘要", "Summary");
  return role;
}

function DailyUsageBarChart({
  series,
  metric,
}: {
  series: LlmUsageTimeseriesPoint[];
  metric: ChartMetric;
}) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);

  const values = useMemo(
    () =>
      series.map((pt) =>
        metric === "cost" ? Math.max(0, pt.cost_usd) : Math.max(0, pt.prompt_tokens + pt.completion_tokens),
      ),
    [series, metric],
  );

  const maxVal = useMemo(() => values.reduce((acc, v) => (v > acc ? v : acc), 0), [values]);
  const hasAnyData = useMemo(() => series.some((pt) => pt.calls > 0), [series]);

  if (!series.length || !hasAnyData) {
    return (
      <EmptyState
        compact
        icon={BarChart3}
        title={bilingual("暂无用量数据", "No usage recorded in this window")}
        desc={bilingual(
          "模型调用产生后，这里会展示每日估算花费与 Token 消耗趋势。",
          "Daily estimated spend and token usage will appear here once LLM calls are recorded.",
        )}
      />
    );
  }

  const width = 680;
  const height = 184;
  const padLeft = 56;
  const padRight = 14;
  const padTop = 14;
  const padBottom = 26;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;
  const safeMax = maxVal > 0 ? maxVal : 1;
  const slotW = plotW / Math.max(1, series.length);
  const barW = Math.max(3, Math.min(24, slotW * 0.68));
  const labelStride = series.length <= 10 ? 1 : series.length <= 35 ? 5 : 15;

  const activeIdx =
    hoveredIdx !== null && hoveredIdx >= 0 && hoveredIdx < series.length ? hoveredIdx : null;
  const activePoint = activeIdx !== null ? series[activeIdx] : null;

  const fmtAxis = (v: number) => (metric === "cost" ? formatCostUsd(v) : formatTokenCount(v));

  return (
    <div className="flex flex-col gap-2">
      <div className="flex min-h-[24px] flex-wrap items-center justify-between gap-2 rounded-md border border-line bg-bg/50 px-2.5 py-1 text-[10.5px]">
        {activePoint ? (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 font-mono tabular-nums text-tx">
            <span className="font-semibold text-[var(--jh-brand)]">{activePoint.date}</span>
            <span>
              {bilingual("花费 ", "Spend ")}
              <strong>{formatCostUsd(activePoint.cost_usd)}</strong>
            </span>
            <span>
              {bilingual("调用 ", "Calls ")}
              <strong>{activePoint.calls}</strong>
            </span>
            <span className="text-tx2">
              {bilingual("输入/输出 ", "In/Out ")}
              {formatTokenCount(activePoint.prompt_tokens)} / {formatTokenCount(activePoint.completion_tokens)}
            </span>
            <span className="text-tx3">
              {bilingual("缓存 ", "Cache ")}
              {formatPercent(activePoint.cache_hit_rate)}
            </span>
          </div>
        ) : (
          <span className="text-tx3">
            {bilingual("悬停柱状图查看单日花费、调用量与缓存命中详情", "Hover any bar to inspect daily spend, call volume, and cache hit rate")}
          </span>
        )}
      </div>

      <div className="w-full overflow-x-auto">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="h-[184px] w-full min-w-[360px] select-none"
          role="img"
          aria-label={
            metric === "cost"
              ? bilingual("每日模型花费柱状图", "Daily LLM spend bar chart")
              : bilingual("每日模型 Token 消耗柱状图", "Daily LLM token usage bar chart")
          }
          onMouseLeave={() => setHoveredIdx(null)}
        >
          {[0, 0.5, 1].map((frac) => {
            const y = padTop + plotH * (1 - frac);
            const axisVal = safeMax * frac;
            return (
              <g key={frac}>
                <line
                  x1={padLeft}
                  y1={y}
                  x2={width - padRight}
                  y2={y}
                  stroke="currentColor"
                  strokeOpacity={frac === 0 ? 0.18 : 0.08}
                  strokeDasharray={frac === 0 ? undefined : "3 3"}
                />
                <text
                  x={padLeft - 6}
                  y={y + 3}
                  textAnchor="end"
                  className="fill-current text-[9.5px] opacity-55"
                  style={{ fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" }}
                >
                  {fmtAxis(axisVal)}
                </text>
              </g>
            );
          })}

          {series.map((pt, idx) => {
            const val = values[idx];
            const barH = val > 0 ? Math.max(2, (val / safeMax) * plotH) : 0;
            const cx = padLeft + slotW * idx + slotW / 2;
            const x = cx - barW / 2;
            const y = padTop + plotH - barH;
            const isActive = activeIdx === idx;
            const showTick = idx === 0 || idx === series.length - 1 || idx % labelStride === 0;
            const shortDate = pt.date.slice(5);

            return (
              <g
                key={pt.date}
                className="cursor-pointer"
                onMouseEnter={() => setHoveredIdx(idx)}
                onFocus={() => setHoveredIdx(idx)}
                tabIndex={0}
              >
                <rect
                  x={padLeft + slotW * idx}
                  y={padTop}
                  width={slotW}
                  height={plotH}
                  fill="transparent"
                />
                {isActive && (
                  <rect
                    x={padLeft + slotW * idx}
                    y={padTop}
                    width={slotW}
                    height={plotH}
                    rx={3}
                    fill="var(--jh-brand)"
                    fillOpacity={0.08}
                  />
                )}
                {barH > 0 ? (
                  <rect
                    x={x}
                    y={y}
                    width={barW}
                    height={barH}
                    rx={Math.min(3, barW / 2)}
                    fill={isActive ? "var(--jh-brand)" : "var(--accent, var(--jh-brand))"}
                    fillOpacity={isActive ? 0.95 : 0.72}
                  />
                ) : (
                  <rect
                    x={x}
                    y={padTop + plotH - 1.5}
                    width={barW}
                    height={1.5}
                    rx={0.75}
                    fill="currentColor"
                    fillOpacity={0.14}
                  />
                )}
                <title>
                  {`${pt.date} · ${formatCostUsd(pt.cost_usd)} · ${pt.calls} calls · ${formatTokenCount(pt.prompt_tokens + pt.completion_tokens)} tokens`}
                </title>
                {showTick && (
                  <text
                    x={cx}
                    y={height - 7}
                    textAnchor="middle"
                    className="fill-current text-[9.5px] opacity-60"
                    style={{ fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" }}
                  >
                    {shortDate}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
      </div>
    </div>
  );
}

export function LlmRoutingAndCostTab() {
  useLocaleKey();

  const [loading, setLoading] = useState(true);
  const [providers, setProviders] = useState<LlmProviderSummary[]>([]);
  const [routing, setRouting] = useState<LlmRoutingConfig>(DEFAULT_ROUTING);
  const [routingDirty, setRoutingDirty] = useState(false);
  const [savingRouting, setSavingRouting] = useState(false);

  const [rangeDays, setRangeDays] = useState<RangeOption>("30");
  const [chartMetric, setChartMetric] = useState<ChartMetric>("cost");
  const [analyticsLoading, setAnalyticsLoading] = useState(false);
  const [summary, setSummary] = useState<LlmUsageSummary | null>(null);
  const [series, setSeries] = useState<LlmUsageTimeseriesPoint[]>([]);

  const [pricingOpen, setPricingOpen] = useState(false);
  const [defaultPricing, setDefaultPricing] = useState<ModelPricingEntry[]>([]);
  const [pricingRows, setPricingRows] = useState<EditablePricingRow[]>([]);
  const [pricingDirty, setPricingDirty] = useState(false);
  const [savingPricing, setSavingPricing] = useState(false);

  const providersById = useMemo(() => {
    const map = new Map<string, LlmProviderSummary>();
    for (const p of providers) map.set(p.id, p);
    return map;
  }, [providers]);

  const providerOptions: SelectOption[] = useMemo(
    () =>
      providers.map((p) => ({
        value: p.id,
        label: p.is_default ? `${p.name} (${bilingual("默认", "Default")})` : p.name,
      })),
    [providers],
  );

  const roleProviderOptions: SelectOption[] = useMemo(
    () => [
      { value: "", label: bilingual("跟随主模型", "Follow Primary") },
      ...providerOptions,
    ],
    [providerOptions],
  );

  const syncPricingRows = useCallback((custom: ModelPricingEntry[]) => {
    setPricingRows(
      custom.map((item) => ({
        key: makeRowKey("price"),
        model_pattern: item.model_pattern,
        input_per_1m: String(item.input_per_1m),
        output_per_1m: String(item.output_per_1m),
        cached_input_per_1m: String(item.cached_input_per_1m),
      })),
    );
    setPricingDirty(false);
  }, []);

  const loadAnalytics = useCallback(async (daysNum: number) => {
    setAnalyticsLoading(true);
    try {
      const [sum, ts] = await Promise.all([
        loadLlmUsageSummary(daysNum),
        loadLlmUsageTimeseries(daysNum),
      ]);
      setSummary(sum);
      setSeries(Array.isArray(ts?.series) ? ts.series : []);
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("加载用量与成本统计失败", "Failed to load LLM usage analytics"),
        true,
      );
    } finally {
      setAnalyticsLoading(false);
    }
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const daysNum = Number(rangeDays);
      const [routingRes, pricingRes, sumRes, tsRes] = await Promise.all([
        loadLlmRouting(),
        loadLlmPricing(),
        loadLlmUsageSummary(daysNum),
        loadLlmUsageTimeseries(daysNum),
      ]);
      setProviders(Array.isArray(routingRes?.providers) ? routingRes.providers : []);
      setRouting(routingRes?.routing ?? DEFAULT_ROUTING);
      setRoutingDirty(false);
      setDefaultPricing(Array.isArray(pricingRes?.defaults) ? pricingRes.defaults : []);
      syncPricingRows(Array.isArray(pricingRes?.custom) ? pricingRes.custom : []);
      setSummary(sumRes);
      setSeries(Array.isArray(tsRes?.series) ? tsRes.series : []);
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("加载模型路由与成本数据失败", "Failed to load routing & cost analytics"),
        true,
      );
    } finally {
      setLoading(false);
    }
  }, [rangeDays, syncPricingRows]);

  useEffect(() => {
    void loadAll();
    // Initial mount load only; range changes trigger loadAnalytics below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleRangeChange = (nextRange: RangeOption) => {
    setRangeDays(nextRange);
    void loadAnalytics(Number(nextRange));
  };

  // --- Routing mutators ---
  const updateRouting = (updater: (prev: LlmRoutingConfig) => LlmRoutingConfig) => {
    setRouting((prev) => updater(prev));
    setRoutingDirty(true);
  };

  const handleAddFallbackHop = () => {
    if (providers.length === 0 || routing.fallback_chain.length >= MAX_FALLBACK_ITEMS) return;
    const defaultProv = providers.find((p) => !p.is_default) ?? providers[0];
    const defaultModel = defaultProv.model || defaultProv.models[0] || "";
    updateRouting((prev) => ({
      ...prev,
      fallback_chain: [
        ...prev.fallback_chain,
        { provider_id: defaultProv.id, model: defaultModel, label: "" },
      ],
    }));
  };

  const handleUpdateFallbackHop = (idx: number, patch: Partial<RouteTarget>) => {
    updateRouting((prev) => {
      const next = prev.fallback_chain.map((item, i) => (i === idx ? { ...item, ...patch } : item));
      return { ...prev, fallback_chain: next };
    });
  };

  const handleMoveFallbackHop = (idx: number, delta: -1 | 1) => {
    const targetIdx = idx + delta;
    if (targetIdx < 0 || targetIdx >= routing.fallback_chain.length) return;
    updateRouting((prev) => {
      const next = [...prev.fallback_chain];
      const [moved] = next.splice(idx, 1);
      next.splice(targetIdx, 0, moved);
      return { ...prev, fallback_chain: next };
    });
  };

  const handleRemoveFallbackHop = (idx: number) => {
    updateRouting((prev) => ({
      ...prev,
      fallback_chain: prev.fallback_chain.filter((_, i) => i !== idx),
    }));
  };

  const handleChangeRoleProvider = (role: AuxLlmRoleKey, providerId: string) => {
    updateRouting((prev) => {
      if (!providerId) {
        return { ...prev, role_routes: { ...prev.role_routes, [role]: null } };
      }
      const prov = providersById.get(providerId);
      const firstModel = prov?.model || prov?.models?.[0] || "";
      return {
        ...prev,
        role_routes: {
          ...prev.role_routes,
          [role]: { provider_id: providerId, model: firstModel },
        },
      };
    });
  };

  const handleChangeRoleModel = (role: AuxLlmRoleKey, model: string) => {
    updateRouting((prev) => {
      const existing = prev.role_routes[role];
      if (!existing) return prev;
      return {
        ...prev,
        role_routes: {
          ...prev.role_routes,
          [role]: { ...existing, model },
        },
      };
    });
  };

  const handleSaveRouting = async () => {
    for (let i = 0; i < routing.fallback_chain.length; i += 1) {
      const hop = routing.fallback_chain[i];
      if (!hop.provider_id.trim() || !hop.model.trim()) {
        toast(
          bilingual(
            `第 ${i + 1} 个故障切换节点需同时选择供应商与模型`,
            `Fallback hop #${i + 1} requires both a provider and a model`,
          ),
          true,
        );
        return;
      }
    }
    for (const r of AUX_ROLES) {
      const target = routing.role_routes[r.key];
      if (target && (!target.provider_id.trim() || !target.model.trim())) {
        toast(
          bilingual(
            `角色 ${r.key} 已指定供应商，请填写或选择对应模型`,
            `Role "${r.key}" requires a model when a provider is selected`,
          ),
          true,
        );
        return;
      }
    }

    setSavingRouting(true);
    try {
      const res = await saveLlmRouting(routing);
      setRouting(res.routing);
      setRoutingDirty(false);
      toast(bilingual("模型路由与故障切换配置已保存", "Routing & fallback configuration saved"));
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("保存路由配置失败", "Failed to save routing configuration"),
        true,
      );
    } finally {
      setSavingRouting(false);
    }
  };

  // --- Pricing overrides mutators ---
  const handleAddPricingRow = (seed?: Partial<ModelPricingEntry>) => {
    setPricingRows((prev) => [
      ...prev,
      {
        key: makeRowKey("price"),
        model_pattern: seed?.model_pattern ?? "",
        input_per_1m: seed?.input_per_1m !== undefined ? String(seed.input_per_1m) : "0",
        output_per_1m: seed?.output_per_1m !== undefined ? String(seed.output_per_1m) : "0",
        cached_input_per_1m: seed?.cached_input_per_1m !== undefined ? String(seed.cached_input_per_1m) : "0",
      },
    ]);
    setPricingDirty(true);
  };

  const handleUpdatePricingRow = (key: string, field: keyof Omit<EditablePricingRow, "key">, value: string) => {
    setPricingRows((prev) => prev.map((row) => (row.key === key ? { ...row, [field]: value } : row)));
    setPricingDirty(true);
  };

  const handleRemovePricingRow = (key: string) => {
    setPricingRows((prev) => prev.filter((row) => row.key !== key));
    setPricingDirty(true);
  };

  const handleSavePricing = async () => {
    const entries: ModelPricingEntry[] = [];
    for (let i = 0; i < pricingRows.length; i += 1) {
      const row = pricingRows[i];
      const pat = row.model_pattern.trim().toLowerCase();
      if (!pat) {
        toast(
          bilingual(`第 ${i + 1} 行模型匹配名不能为空`, `Row #${i + 1}: model pattern is required`),
          true,
        );
        return;
      }
      const inVal = Number(row.input_per_1m);
      const outVal = Number(row.output_per_1m);
      const cachedVal = Number(row.cached_input_per_1m || "0");
      if (!Number.isFinite(inVal) || inVal < 0 || !Number.isFinite(outVal) || outVal < 0 || !Number.isFinite(cachedVal) || cachedVal < 0) {
        toast(
          bilingual(`单价须为非负数字（${pat}）`, `Pricing values must be non-negative numbers (${pat})`),
          true,
        );
        return;
      }
      entries.push({
        model_pattern: pat,
        input_per_1m: inVal,
        output_per_1m: outVal,
        cached_input_per_1m: cachedVal,
      });
    }

    setSavingPricing(true);
    try {
      const res = await saveLlmPricing({ entries, replace_all: true });
      syncPricingRows(res.custom ?? []);
      toast(bilingual("模型单价覆盖已保存", "Model pricing overrides saved"));
    } catch (err) {
      toast(
        err instanceof Error
          ? err.message
          : bilingual("保存单价配置失败", "Failed to save model pricing overrides"),
        true,
      );
    } finally {
      setSavingPricing(false);
    }
  };

  const totalTokens = (summary?.total_prompt_tokens ?? 0) + (summary?.total_completion_tokens ?? 0);

  return (
    <div className="flex flex-col gap-3">
      {/* Section 1: Fallback & Role Routing */}
      <section className="jh-surface flex flex-col gap-3 rounded-[11px] px-3.5 py-3">
        <header className="flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <GitBranch size={14} strokeWidth={1.8} className="shrink-0 text-accent" />
            <h3 className="truncate text-[12.5px] font-semibold">
              {bilingual("故障切换与角色路由", "Fallback & Role Routing")}
            </h3>
          </div>
          {routing.fallback_enabled ? (
            <Pill tone="ok">
              {bilingual(
                `故障切换已启用 · ${routing.fallback_chain.length} 节点`,
                `Fallback on · ${routing.fallback_chain.length} hops`,
              )}
            </Pill>
          ) : (
            <Pill tone="idle">{bilingual("故障切换已关闭", "Fallback off")}</Pill>
          )}
          <Button
            size="sm"
            variant="primary"
            onClick={() => void handleSaveRouting()}
            disabled={loading || savingRouting || !routingDirty}
          >
            <Save size={12} strokeWidth={1.8} />
            {savingRouting
              ? bilingual("保存中…", "Saving…")
              : bilingual("保存路由配置", "Save Routing")}
          </Button>
        </header>

        <p className="text-[10.5px] leading-relaxed text-tx3">
          {bilingual(
            "当主模型遇到限流 (429)、上游 5xx 或连接超时且尚未开始流式输出时，按顺序自动切换至备选模型；不会对 400/401/403 鉴权错误或手动取消触发切换。",
            "Automatically fails over in order when the primary model hits rate limits (429), upstream 5xx, or timeouts before streaming begins. Auth errors (400/401/403) and cancellations never trigger failover.",
          )}
        </p>

        {/* Master switch + max fallbacks */}
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-line bg-bg/50 px-3 py-2.5">
          <div className="flex items-center gap-3">
            <Switch
              on={routing.fallback_enabled}
              onToggle={() =>
                updateRouting((prev) => ({ ...prev, fallback_enabled: !prev.fallback_enabled }))
              }
              label={bilingual("启用模型故障切换链", "Enable Fallback Chain")}
            />
            <div
              className="flex cursor-pointer flex-col select-none"
              onClick={() =>
                updateRouting((prev) => ({ ...prev, fallback_enabled: !prev.fallback_enabled }))
              }
            >
              <span className="text-[11.5px] font-medium text-tx">
                {bilingual("启用模型故障切换链", "Enable Fallback Chain")}
              </span>
              <span className="text-[10px] text-tx3">
                {bilingual(
                  "按下方优先级依次尝试备选供应商与模型",
                  "Try backup providers and models sequentially by priority",
                )}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <span className="text-[10.5px] text-tx3">
              {bilingual("最大切换次数", "Max Fallbacks")}
            </span>
            <Segment<string>
              value={String(routing.max_fallbacks)}
              options={["1", "2", "3", "4", "5"].map((n) => ({ value: n, label: n }))}
              onChange={(val) =>
                updateRouting((prev) => ({ ...prev, max_fallbacks: Number(val) }))
              }
            />
          </div>
        </div>

        {/* Fallback chain list */}
        <div className="flex flex-col gap-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] font-semibold text-tx2">
              {bilingual("备选模型链路（按顺序尝试）", "Fallback Chain (Priority Order)")}
            </span>
            <Button
              size="sm"
              variant="outline"
              onClick={handleAddFallbackHop}
              disabled={providers.length === 0 || routing.fallback_chain.length >= MAX_FALLBACK_ITEMS}
            >
              <Plus size={12} strokeWidth={1.8} />
              {bilingual("添加备选节点", "Add Fallback Hop")}
            </Button>
          </div>

          {providers.length === 0 ? (
            <div className="rounded-lg border border-dashed border-line bg-bg/40 px-3 py-3 text-[11px] text-tx3">
              {bilingual(
                "尚未配置可用的对话模型供应商，请先在「模型配置」中添加。",
                "No chat AI providers configured yet. Add one under Providers first.",
              )}
            </div>
          ) : routing.fallback_chain.length === 0 ? (
            <div className="rounded-lg border border-dashed border-line bg-bg/40 px-3 py-3 text-[11px] text-tx3">
              {bilingual(
                "当前未添加备选节点。点击右上角「添加备选节点」构建故障切换链（最多 8 个）。",
                "No fallback hops configured. Click Add Fallback Hop to build a failover chain (up to 8 entries).",
              )}
            </div>
          ) : (
            <div className="flex flex-col gap-1.5">
              {routing.fallback_chain.map((hop, idx) => {
                const prov = providersById.get(hop.provider_id);
                const modelList = modelsForProvider(prov, hop.model);
                const modelOpts: SelectOption[] = modelList.map((m) => ({ value: m, label: m }));
                return (
                  <div
                    key={`${hop.provider_id}_${idx}`}
                    className="grid grid-cols-1 items-center gap-2 rounded-lg border border-line bg-bg/50 px-2.5 py-2 sm:grid-cols-[28px_minmax(130px,1fr)_minmax(150px,1.2fr)_minmax(100px,0.8fr)_auto]"
                  >
                    <span className="font-mono text-[10.5px] font-semibold tabular-nums text-tx3">
                      #{idx + 1}
                    </span>

                    <Select
                      size="sm"
                      value={hop.provider_id}
                      options={providerOptions}
                      placeholder={bilingual("选择供应商", "Select provider")}
                      ariaLabel={bilingual(`备选节点 ${idx + 1} 供应商`, `Fallback hop ${idx + 1} provider`)}
                      onChange={(pid) => {
                        const nextProv = providersById.get(pid);
                        const nextModel = nextProv?.model || nextProv?.models?.[0] || "";
                        handleUpdateFallbackHop(idx, { provider_id: pid, model: nextModel });
                      }}
                    />

                    {modelOpts.length > 0 ? (
                      <Select
                        size="sm"
                        mono
                        searchable={modelOpts.length > 8}
                        value={hop.model}
                        options={modelOpts}
                        placeholder={bilingual("选择模型", "Select model")}
                        ariaLabel={bilingual(`备选节点 ${idx + 1} 模型`, `Fallback hop ${idx + 1} model`)}
                        onChange={(model) => handleUpdateFallbackHop(idx, { model })}
                      />
                    ) : (
                      <Input
                        value={hop.model}
                        onChange={(e) => handleUpdateFallbackHop(idx, { model: e.target.value })}
                        placeholder={bilingual("输入模型 ID", "Model ID")}
                        className="h-7 font-mono text-[11px]"
                      />
                    )}

                    <Input
                      value={hop.label ?? ""}
                      onChange={(e) => handleUpdateFallbackHop(idx, { label: e.target.value })}
                      placeholder={bilingual("备注（可选）", "Label (optional)")}
                      className="h-7 text-[11px]"
                    />

                    <div className="flex items-center justify-end gap-0.5">
                      <IconButton
                        size="sm"
                        label={bilingual("上移", "Move up")}
                        disabled={idx === 0}
                        onClick={() => handleMoveFallbackHop(idx, -1)}
                      >
                        <ArrowUp size={13} strokeWidth={1.8} />
                      </IconButton>
                      <IconButton
                        size="sm"
                        label={bilingual("下移", "Move down")}
                        disabled={idx === routing.fallback_chain.length - 1}
                        onClick={() => handleMoveFallbackHop(idx, 1)}
                      >
                        <ArrowDown size={13} strokeWidth={1.8} />
                      </IconButton>
                      <IconButton
                        size="sm"
                        label={bilingual("删除节点", "Remove hop")}
                        onClick={() => handleRemoveFallbackHop(idx)}
                      >
                        <Trash2 size={13} strokeWidth={1.8} />
                      </IconButton>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Role Routing Table */}
        <div className="flex flex-col gap-2 border-t border-line pt-3">
          <div className="flex flex-col gap-0.5">
            <span className="text-[11px] font-semibold text-tx2">
              {bilingual("按角色路由（成本与性能分工）", "Role-Based Routing")}
            </span>
            <span className="text-[10px] text-tx3">
              {bilingual(
                "为辅助任务指定轻量低价模型；未配置时自动跟随当前对话主模型。",
                "Assign lighter or specialized models to auxiliary roles; defaults to following the active primary model.",
              )}
            </span>
          </div>

          <div className="flex flex-col gap-1.5">
            {AUX_ROLES.map((roleDef) => {
              const target = routing.role_routes[roleDef.key] ?? null;
              const selectedPid = target?.provider_id ?? "";
              const selectedProv = selectedPid ? providersById.get(selectedPid) : undefined;
              const roleModels = modelsForProvider(selectedProv, target?.model);
              const roleModelOpts: SelectOption[] = roleModels.map((m) => ({ value: m, label: m }));

              return (
                <div
                  key={roleDef.key}
                  className="grid grid-cols-1 items-center gap-2 rounded-lg border border-line bg-bg/50 px-3 py-2 md:grid-cols-[minmax(180px,1.2fr)_minmax(150px,1fr)_minmax(160px,1.1fr)]"
                >
                  <div className="flex min-w-0 flex-col">
                    <span className="truncate text-[11.5px] font-medium text-tx">
                      {roleDef.title()}
                    </span>
                    <span className="text-[10px] text-tx3">{roleDef.desc()}</span>
                  </div>

                  <Select
                    size="sm"
                    value={selectedPid}
                    options={roleProviderOptions}
                    ariaLabel={bilingual(`${roleDef.key} 供应商`, `${roleDef.key} provider`)}
                    onChange={(pid) => handleChangeRoleProvider(roleDef.key, pid)}
                  />

                  {selectedPid ? (
                    roleModelOpts.length > 0 ? (
                      <Select
                        size="sm"
                        mono
                        searchable={roleModelOpts.length > 8}
                        value={target?.model ?? ""}
                        options={roleModelOpts}
                        placeholder={bilingual("选择模型", "Select model")}
                        ariaLabel={bilingual(`${roleDef.key} 模型`, `${roleDef.key} model`)}
                        onChange={(m) => handleChangeRoleModel(roleDef.key, m)}
                      />
                    ) : (
                      <Input
                        value={target?.model ?? ""}
                        onChange={(e) => handleChangeRoleModel(roleDef.key, e.target.value)}
                        placeholder={bilingual("输入模型 ID", "Model ID")}
                        className="h-7 font-mono text-[11px]"
                      />
                    )
                  ) : (
                    <div className="flex items-center">
                      <Pill tone="idle">
                        {bilingual("跟随当前主模型", "Follows active primary model")}
                      </Pill>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </section>

      {/* Section 2: Cost & Usage Analytics */}
      <section className="jh-surface flex flex-col gap-3 rounded-[11px] px-3.5 py-3">
        <header className="flex flex-wrap items-center gap-2">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Coins size={14} strokeWidth={1.8} className="shrink-0 text-accent" />
            <h3 className="truncate text-[12.5px] font-semibold">
              {bilingual("用量与成本看板", "Cost & Usage Analytics")}
            </h3>
          </div>
          <Segment<RangeOption>
            value={rangeDays}
            options={[
              { value: "7", label: "7d" },
              { value: "30", label: "30d" },
              { value: "90", label: "90d" },
            ]}
            onChange={handleRangeChange}
          />
          <Button
            size="sm"
            variant="outline"
            disabled={analyticsLoading}
            onClick={() => void loadAnalytics(Number(rangeDays))}
          >
            <RefreshCw
              size={12}
              strokeWidth={1.8}
              className={analyticsLoading ? "animate-spin" : undefined}
            />
            {bilingual("刷新", "Refresh")}
          </Button>
        </header>

        {/* 4 KPI Cards */}
        <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
          <div className="flex flex-col gap-1 rounded-lg border border-line bg-bg/50 px-3 py-2.5">
            <div className="flex items-center justify-between text-[10.5px] text-tx3">
              <span>{bilingual("估算总花费", "Estimated Spend")}</span>
              <Coins size={12} strokeWidth={1.8} className="text-accent" />
            </div>
            <div className="font-mono text-[18px] font-semibold tabular-nums text-tx">
              {formatCostUsd(summary?.total_cost_usd ?? 0)}
            </div>
            <div className="font-mono text-[10px] tabular-nums text-tx3">
              {bilingual(
                `${summary?.total_calls ?? 0} 次调用`,
                `${summary?.total_calls ?? 0} calls`,
              )}
            </div>
          </div>

          <div className="flex flex-col gap-1 rounded-lg border border-line bg-bg/50 px-3 py-2.5">
            <div className="flex items-center justify-between text-[10.5px] text-tx3">
              <span>{bilingual("总 Token 用量", "Total Tokens")}</span>
              <Cpu size={12} strokeWidth={1.8} className="text-accent" />
            </div>
            <div className="font-mono text-[18px] font-semibold tabular-nums text-tx">
              {formatTokenCount(totalTokens)}
            </div>
            <div className="font-mono text-[10px] tabular-nums text-tx3">
              {formatTokenCount(summary?.total_prompt_tokens ?? 0)} /{" "}
              {formatTokenCount(summary?.total_completion_tokens ?? 0)}
            </div>
          </div>

          <div className="flex flex-col gap-1 rounded-lg border border-line bg-bg/50 px-3 py-2.5">
            <div className="flex items-center justify-between text-[10.5px] text-tx3">
              <span>{bilingual("Prompt Cache 命中率", "Prompt Cache Hit Rate")}</span>
              <Database size={12} strokeWidth={1.8} className="text-teal" />
            </div>
            <div className="font-mono text-[18px] font-semibold tabular-nums text-tx">
              {formatPercent(summary?.cache_hit_rate ?? 0)}
            </div>
            <div className="font-mono text-[10px] tabular-nums text-tx3">
              {bilingual(
                `缓存命中 ${formatTokenCount(summary?.total_cached_tokens ?? 0)}`,
                `${formatTokenCount(summary?.total_cached_tokens ?? 0)} cached`,
              )}
            </div>
          </div>

          <div className="flex flex-col gap-1 rounded-lg border border-line bg-bg/50 px-3 py-2.5">
            <div className="flex items-center justify-between text-[10.5px] text-tx3">
              <span>{bilingual("自动故障切换次数", "Auto Fallbacks")}</span>
              <ShieldAlert size={12} strokeWidth={1.8} className="text-amber" />
            </div>
            <div className="font-mono text-[18px] font-semibold tabular-nums text-tx">
              {summary?.fallback_count ?? 0}
            </div>
            <div className="text-[10px] text-tx3">
              {bilingual(`最近 ${rangeDays} 天接管成功`, `Recovered in last ${rangeDays}d`)}
            </div>
          </div>
        </div>

        {/* Daily SVG Bar Chart */}
        <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/40 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[11px] font-semibold text-tx2">
              {bilingual("每日趋势", "Daily Trend")}
            </span>
            <Segment<ChartMetric>
              value={chartMetric}
              options={[
                { value: "cost", label: bilingual("每日花费 (USD)", "Daily Spend (USD)") },
                { value: "tokens", label: bilingual("每日 Token", "Daily Tokens") },
              ]}
              onChange={setChartMetric}
            />
          </div>
          <DailyUsageBarChart series={series} metric={chartMetric} />
        </div>

        {/* Role summary chips */}
        {summary && summary.by_role.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[10.5px] font-medium text-tx3">
              {bilingual("按角色分布：", "By Role:")}
            </span>
            {summary.by_role.map((row) => (
              <Pill key={row.role} tone="idle" className="font-mono">
                <span>{roleLabel(row.role)}</span>
                <span className="opacity-75">·</span>
                <span>{row.calls}</span>
                <span className="opacity-75">·</span>
                <span>{formatCostUsd(row.cost_usd)}</span>
              </Pill>
            ))}
          </div>
        )}

        {/* Breakdown Tables: By Model & By Site */}
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
          {/* By Model */}
          <div className="flex flex-col overflow-hidden rounded-lg border border-line bg-bg/40">
            <div className="flex items-center justify-between border-b border-line bg-[var(--jh-sidebar)]/40 px-3 py-2">
              <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-tx">
                <Cpu size={12} strokeWidth={1.8} className="text-tx2" />
                {bilingual("按模型统计", "By Model")}
              </span>
              <span className="font-mono text-[10px] text-tx3">
                Top {summary?.by_model.length ?? 0}
              </span>
            </div>
            {summary && summary.by_model.length > 0 ? (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-[11px]">
                  <thead>
                    <tr className="border-b border-line text-[10px] text-tx3">
                      <th className="px-2.5 py-1.5 font-medium">{bilingual("模型", "Model")}</th>
                      <th className="px-2 py-1.5 text-right font-medium">{bilingual("调用", "Calls")}</th>
                      <th className="px-2 py-1.5 text-right font-medium">{bilingual("Token", "Tokens")}</th>
                      <th className="px-2 py-1.5 text-right font-medium">{bilingual("缓存", "Cache")}</th>
                      <th className="px-2.5 py-1.5 text-right font-medium">{bilingual("花费", "Spend")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {summary.by_model.map((row) => (
                      <tr key={row.model || "_empty"} className="border-b border-line/60 last:border-b-0">
                        <td
                          className="max-w-[160px] truncate px-2.5 py-1.5 font-mono text-[10.5px] text-tx"
                          title={row.model}
                        >
                          {row.model || bilingual("未知模型", "Unknown")}
                        </td>
                        <td className="px-2 py-1.5 text-right font-mono tabular-nums text-tx2">
                          {row.calls}
                        </td>
                        <td className="px-2 py-1.5 text-right font-mono tabular-nums text-tx2">
                          {formatTokenCount(row.prompt_tokens + row.completion_tokens)}
                        </td>
                        <td className="px-2 py-1.5 text-right font-mono tabular-nums text-tx3">
                          {formatPercent(row.cache_hit_rate, 0)}
                        </td>
                        <td className="px-2.5 py-1.5 text-right font-mono font-medium tabular-nums text-tx">
                          {formatCostUsd(row.cost_usd)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="px-3 py-6 text-center text-[11px] text-tx3">
                {bilingual("暂无按模型用量记录", "No model usage data yet")}
              </div>
            )}
          </div>

          {/* By Site */}
          <div className="flex flex-col overflow-hidden rounded-lg border border-line bg-bg/40">
            <div className="flex items-center justify-between border-b border-line bg-[var(--jh-sidebar)]/40 px-3 py-2">
              <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-tx">
                <Globe size={12} strokeWidth={1.8} className="text-tx2" />
                {bilingual("按站点统计", "By Site")}
              </span>
              <span className="font-mono text-[10px] text-tx3">
                Top {summary?.by_site.length ?? 0}
              </span>
            </div>
            {summary && summary.by_site.length > 0 ? (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-[11px]">
                  <thead>
                    <tr className="border-b border-line text-[10px] text-tx3">
                      <th className="px-2.5 py-1.5 font-medium">{bilingual("站点", "Site")}</th>
                      <th className="px-2 py-1.5 text-right font-medium">{bilingual("调用", "Calls")}</th>
                      <th className="px-2 py-1.5 text-right font-medium">{bilingual("Token", "Tokens")}</th>
                      <th className="px-2.5 py-1.5 text-right font-medium">{bilingual("花费", "Spend")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {summary.by_site.map((row) => (
                      <tr key={row.site || "_direct"} className="border-b border-line/60 last:border-b-0">
                        <td
                          className="max-w-[180px] truncate px-2.5 py-1.5 font-mono text-[10.5px] text-tx"
                          title={row.site || bilingual("直接对话", "Direct")}
                        >
                          {row.site || bilingual("直接对话 / 未关联", "Direct / Unassigned")}
                        </td>
                        <td className="px-2 py-1.5 text-right font-mono tabular-nums text-tx2">
                          {row.calls}
                        </td>
                        <td className="px-2 py-1.5 text-right font-mono tabular-nums text-tx2">
                          {formatTokenCount(row.prompt_tokens + row.completion_tokens)}
                        </td>
                        <td className="px-2.5 py-1.5 text-right font-mono font-medium tabular-nums text-tx">
                          {formatCostUsd(row.cost_usd)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="px-3 py-6 text-center text-[11px] text-tx3">
                {bilingual("暂无按站点用量记录", "No site usage data yet")}
              </div>
            )}
          </div>
        </div>

        {/* Collapsible Model Pricing Overrides Editor */}
        <div className="overflow-hidden rounded-lg border border-line bg-bg/40">
          <button
            type="button"
            onClick={() => setPricingOpen((prev) => !prev)}
            aria-expanded={pricingOpen}
            className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition-colors hover:bg-[var(--jh-hover)]"
          >
            <span className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold text-tx">
              {pricingOpen ? (
                <ChevronDown size={14} strokeWidth={1.8} className="text-tx2" />
              ) : (
                <ChevronRight size={14} strokeWidth={1.8} className="text-tx2" />
              )}
              {bilingual("模型单价配置（USD / 1M Tokens）", "Model Pricing Overrides (USD / 1M Tokens)")}
            </span>
            <span className="flex items-center gap-2">
              <Pill tone={pricingRows.length > 0 ? "accent" : "idle"}>
                {bilingual(`${pricingRows.length} 项自定义覆盖`, `${pricingRows.length} custom overrides`)}
              </Pill>
            </span>
          </button>

          {pricingOpen && (
            <div className="flex flex-col gap-3 border-t border-line px-3 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-[10.5px] text-tx3">
                  {bilingual(
                    "自定义单价优先于内置模型费率，支持按精确模型名或最长前缀匹配。",
                    "Custom overrides take precedence over built-in pricing via exact match, then longest prefix/substring.",
                  )}
                </p>
                <div className="flex items-center gap-1.5">
                  <Button size="sm" variant="outline" onClick={() => handleAddPricingRow()}>
                    <Plus size={12} strokeWidth={1.8} />
                    {bilingual("新增单价规则", "Add Override")}
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={savingPricing || !pricingDirty}
                    onClick={() => void handleSavePricing()}
                  >
                    <Save size={12} strokeWidth={1.8} />
                    {savingPricing
                      ? bilingual("保存中…", "Saving…")
                      : bilingual("保存单价", "Save Pricing")}
                  </Button>
                </div>
              </div>

              {pricingRows.length > 0 ? (
                <div className="flex flex-col gap-1.5">
                  <div className="hidden grid-cols-[minmax(140px,1.4fr)_repeat(3,minmax(90px,1fr))_32px] gap-2 px-1 text-[10px] font-medium text-tx3 sm:grid">
                    <span>{bilingual("模型匹配模式", "Model Pattern")}</span>
                    <span>{bilingual("输入 / 1M ($)", "Input / 1M ($)")}</span>
                    <span>{bilingual("输出 / 1M ($)", "Output / 1M ($)")}</span>
                    <span>{bilingual("缓存输入 / 1M ($)", "Cached / 1M ($)")}</span>
                    <span />
                  </div>
                  {pricingRows.map((row) => (
                    <div
                      key={row.key}
                      className="grid grid-cols-1 items-center gap-2 rounded-md border border-line bg-bg/60 p-2 sm:grid-cols-[minmax(140px,1.4fr)_repeat(3,minmax(90px,1fr))_32px]"
                    >
                      <Input
                        value={row.model_pattern}
                        onChange={(e) => handleUpdatePricingRow(row.key, "model_pattern", e.target.value)}
                        placeholder="e.g. claude-sonnet-4"
                        className="h-7 font-mono text-[11px]"
                      />
                      <Input
                        type="number"
                        min="0"
                        step="0.001"
                        value={row.input_per_1m}
                        onChange={(e) => handleUpdatePricingRow(row.key, "input_per_1m", e.target.value)}
                        aria-label={bilingual("输入单价", "Input per 1M USD")}
                        className="h-7 font-mono text-[11px]"
                      />
                      <Input
                        type="number"
                        min="0"
                        step="0.001"
                        value={row.output_per_1m}
                        onChange={(e) => handleUpdatePricingRow(row.key, "output_per_1m", e.target.value)}
                        aria-label={bilingual("输出单价", "Output per 1M USD")}
                        className="h-7 font-mono text-[11px]"
                      />
                      <Input
                        type="number"
                        min="0"
                        step="0.001"
                        value={row.cached_input_per_1m}
                        onChange={(e) =>
                          handleUpdatePricingRow(row.key, "cached_input_per_1m", e.target.value)
                        }
                        aria-label={bilingual("缓存输入单价", "Cached input per 1M USD")}
                        className="h-7 font-mono text-[11px]"
                      />
                      <IconButton
                        size="sm"
                        label={bilingual("删除覆盖", "Delete override")}
                        onClick={() => handleRemovePricingRow(row.key)}
                      >
                        <Trash2 size={13} strokeWidth={1.8} />
                      </IconButton>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="rounded-md border border-dashed border-line px-3 py-2.5 text-[10.5px] text-tx3">
                  {bilingual(
                    "当前全部使用内置参考费率。可点击下方任意内置模型快速创建自定义覆盖。",
                    "Using built-in reference rates for all models. Click any built-in rate below to create a custom override.",
                  )}
                </div>
              )}

              {/* Built-in Defaults Reference */}
              {defaultPricing.length > 0 && (
                <div className="flex flex-col gap-1.5 border-t border-line pt-2.5">
                  <span className="text-[10.5px] font-medium text-tx3">
                    {bilingual(
                      "内置参考费率（点击可添加覆盖）",
                      "Built-in Reference Rates (click to override)",
                    )}
                  </span>
                  <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                    {defaultPricing.map((item) => {
                      const alreadyOverridden = pricingRows.some(
                        (r) => r.model_pattern.trim().toLowerCase() === item.model_pattern.toLowerCase(),
                      );
                      return (
                        <button
                          key={item.model_pattern}
                          type="button"
                          disabled={alreadyOverridden}
                          onClick={() => handleAddPricingRow(item)}
                          className={cn(
                            "flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-left transition-colors",
                            alreadyOverridden
                              ? "cursor-default border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)]/50 opacity-75"
                              : "border-line bg-bg/50 hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-hover)]",
                          )}
                        >
                          <span className="truncate font-mono text-[10.5px] font-medium text-tx">
                            {item.model_pattern}
                          </span>
                          <span className="shrink-0 font-mono text-[9.5px] tabular-nums text-tx3">
                            ${item.input_per_1m}/${item.output_per_1m}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      </section>
    </div>
  );
}

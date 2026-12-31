import { tr } from "@/i18n";
import { useMemo, useRef, useState } from "react";
import { Check, Plus, RefreshCw, Search, Star } from "lucide-react";
import { Button, Input } from "@/components/ui/primitives";
import type { ProviderModel, ProviderModelConfig } from "./settingsApi";

const CONTEXT_PRESETS: Array<{ label: string; value: number }> = [
  { label: "128k", value: 128_000 },
  { label: "200k", value: 200_000 },
  { label: "256k", value: 256_000 },
  { label: "1M", value: 1_000_000 },
];

function fmtWindowBadge(tokens?: number): string {
  const n = Number(tokens ?? 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1_000_000) {
    const m = n / 1_000_000;
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`;
  }
  return `${Math.round(n / 1000)}k`;
}

const GROUP_ORDER = [
  "Anthropic",
  "OpenAI",
  "Google",
  "DeepSeek",
  "月之暗面",
  "通义千问",
  "智谱 GLM",
  "xAI",
  "Meta",
  "其他",
] as const;

type ModelGroup = (typeof GROUP_ORDER)[number];

function groupDisplayLabel(group: ModelGroup): string {
  switch (group) {
    case "月之暗面":
      return tr("月之暗面");
    case "通义千问":
      return tr("通义千问");
    case "智谱 GLM":
      return tr("智谱 GLM");
    case "其他":
      return tr("其他");
    default:
      return group;
  }
}

function classifyModelGroup(modelId: string, label?: string): ModelGroup {
  const s = `${modelId} ${label ?? ""}`.toLowerCase();
  if (/\bclaude\b|anthropic/.test(s)) return "Anthropic";
  if (/\bgpt[-_ ]|\bo[134](?:[-_ ]|$)|chatgpt|openai/.test(s)) return "OpenAI";
  if (/\bgemini\b|\bgemma\b|google/.test(s)) return "Google";
  if (/deepseek/.test(s)) return "DeepSeek";
  if (/kimi|moonshot/.test(s)) return "月之暗面";
  if (/\bqwen\b|\bqwq\b|tongyi/.test(s)) return "通义千问";
  if (/\bglm[-_ ]|chatglm|zhipu/.test(s)) return "智谱 GLM";
  if (/\bgrok\b|xai/.test(s)) return "xAI";
  if (/\bllama\b|meta-llama/.test(s)) return "Meta";
  return "其他";
}

function buildFilterMatcher(rawFilter: string): (candidate: string) => boolean {
  const q = rawFilter.trim();
  if (!q) return () => true;
  if (q.toLowerCase().startsWith("re:")) {
    const pattern = q.slice(3).trim();
    if (!pattern) return () => true;
    try {
      const re = new RegExp(pattern, "i");
      return (candidate) => re.test(candidate);
    } catch {
      return () => false;
    }
  }
  if (q.includes("*")) {
    const escaped = q
      .replace(/[.+?^${}()|[\]\\]/g, "\\$&")
      .replace(/\*/g, ".*");
    try {
      const re = new RegExp(escaped, "i");
      return (candidate) => re.test(candidate);
    } catch {
      return () => false;
    }
  }
  const low = q.toLowerCase();
  return (candidate) => candidate.toLowerCase().includes(low);
}

interface MergedModelItem {
  id: string;
  label: string;
  contextWindow?: number;
  maxOutputTokens?: number;
  reasoningEfforts?: string[];
  free?: boolean;
  group: ModelGroup;
  selected: boolean;
  isPrimary: boolean;
}

export function ProviderModelPicker({
  primaryModel,
  selectedModels,
  modelConfigs,
  fetchedModels,
  fetching,
  canFetch,
  onChange,
  onFetch,
}: {
  primaryModel: string;
  selectedModels: string[];
  modelConfigs: Record<string, ProviderModelConfig>;
  fetchedModels: ProviderModel[];
  fetching: boolean;
  canFetch: boolean;
  onChange: (next: {
    primaryModel: string;
    models: string[];
    modelConfigs: Record<string, ProviderModelConfig>;
  }) => void;
  onFetch: () => void;
}) {
  const [filterText, setFilterText] = useState("");
  const [manualId, setManualId] = useState("");
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [focusedCtxModel, setFocusedCtxModel] = useState("");
  const [ctxExpanded, setCtxExpanded] = useState(false);
  const ctxInputRefs = useRef<Record<string, HTMLInputElement | null>>({});

  const selectedList = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    const add = (raw: string) => {
      const clean = raw.trim();
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      out.push(clean);
    };
    if (primaryModel.trim()) add(primaryModel);
    for (const m of selectedModels) add(m);
    return out;
  }, [primaryModel, selectedModels]);

  const selectedSet = useMemo(() => new Set(selectedList), [selectedList]);

  const catalogById = useMemo(() => {
    const map = new Map<string, ProviderModel>();
    for (const m of fetchedModels) {
      if (m.id) map.set(m.id, m);
    }
    return map;
  }, [fetchedModels]);

  const grouped = useMemo(() => {
    const matcher = buildFilterMatcher(filterText);
    const merged: MergedModelItem[] = [];
    const seen = new Set<string>();

    const push = (id: string) => {
      const clean = id.trim();
      if (!clean || seen.has(clean)) return;
      seen.add(clean);
      const cat = catalogById.get(clean);
      const cfg = modelConfigs[clean];
      const rawLabel = cfg?.label || cat?.label || clean;
      const displayLabel = rawLabel.includes(" (") ? rawLabel : rawLabel;
      if (!matcher(`${clean} ${displayLabel}`)) return;
      merged.push({
        id: clean,
        label: displayLabel,
        contextWindow: cfg?.context_window || cat?.context_window,
        maxOutputTokens: cfg?.max_output_tokens || cat?.max_output_tokens,
        reasoningEfforts: cfg?.reasoning_efforts ?? cat?.reasoning_efforts,
        free: cfg?.free || /(?:^|[:/-])free(?:$|[:/-])/i.test(clean),
        group: classifyModelGroup(clean, displayLabel),
        selected: selectedSet.has(clean),
        isPrimary: clean === primaryModel.trim(),
      });
    };

    // Keep selected models first so they are always visible.
    if (primaryModel.trim()) push(primaryModel);
    for (const m of selectedModels) push(m);
    for (const m of fetchedModels) push(m.id);

    const byGroup = new Map<string, MergedModelItem[]>();
    for (const item of merged) {
      const arr = byGroup.get(item.group) ?? [];
      arr.push(item);
      byGroup.set(item.group, arr);
    }

    const groups: Array<{ name: ModelGroup; items: MergedModelItem[] }> = [];
    for (const gName of GROUP_ORDER) {
      const items = byGroup.get(gName);
      if (items?.length) {
        items.sort((a, b) => Number(b.selected) - Number(a.selected) || Number(b.isPrimary) - Number(a.isPrimary));
        groups.push({ name: gName, items });
      }
    }
    return groups;
  }, [filterText, primaryModel, selectedModels, fetchedModels, catalogById, modelConfigs, selectedSet]);

  function buildConfigFor(id: string): ProviderModelConfig | undefined {
    const existing = modelConfigs[id];
    const cat = catalogById.get(id);
    if (!existing && !cat) return undefined;
    const cfg: ProviderModelConfig = { ...(existing ?? {}) };
    if (!cfg.label && cat?.label && cat.label !== id) cfg.label = cat.label;
    if (!cfg.context_window && cat?.context_window) cfg.context_window = cat.context_window;
    if (!cfg.max_output_tokens && cat?.max_output_tokens) cfg.max_output_tokens = cat.max_output_tokens;
    if ((!cfg.reasoning_efforts || !cfg.reasoning_efforts.length) && cat?.reasoning_efforts?.length) {
      cfg.reasoning_efforts = cat.reasoning_efforts;
    }
    if (/(?:^|[:/-])free(?:$|[:/-])/i.test(id)) cfg.free = true;
    return Object.keys(cfg).length ? cfg : undefined;
  }

  function toggleModel(id: string) {
    const clean = id.trim();
    if (!clean) return;
    const curList = Array.from(selectedSet);
    const nextConfigs = { ...modelConfigs };
    if (selectedSet.has(clean)) {
      if (curList.length <= 1) return; // keep at least 1 selected model
      const nextList = curList.filter((m) => m !== clean);
      const nextPrimary = primaryModel.trim() === clean ? nextList[0] : primaryModel.trim();
      onChange({ primaryModel: nextPrimary, models: nextList, modelConfigs: nextConfigs });
    } else {
      const nextList = [...curList, clean];
      const cfg = buildConfigFor(clean);
      if (cfg) nextConfigs[clean] = cfg;
      const nextPrimary = primaryModel.trim() || clean;
      onChange({ primaryModel: nextPrimary, models: nextList, modelConfigs: nextConfigs });
    }
  }

  function setPrimary(id: string) {
    const clean = id.trim();
    if (!clean) return;
    const curList = Array.from(selectedSet);
    const nextList = curList.includes(clean)
      ? [clean, ...curList.filter((m) => m !== clean)]
      : [clean, ...curList];
    const nextConfigs = { ...modelConfigs };
    const cfg = buildConfigFor(clean);
    if (cfg) nextConfigs[clean] = cfg;
    onChange({ primaryModel: clean, models: nextList, modelConfigs: nextConfigs });
  }

  function updateModelContextWindow(id: string, rawTokens: number) {
    const clean = id.trim();
    if (!clean) return;
    const clamped = Number.isFinite(rawTokens) && rawTokens > 0 ? Math.min(Math.floor(rawTokens), 10_000_000) : 0;
    const nextConfigs = { ...modelConfigs };
    const existing = { ...(nextConfigs[clean] ?? {}) };
    if (clamped > 0) {
      existing.context_window = clamped;
      nextConfigs[clean] = existing;
    } else {
      delete existing.context_window;
      if (Object.keys(existing).length > 0) {
        nextConfigs[clean] = existing;
      } else {
        delete nextConfigs[clean];
      }
    }
    onChange({
      primaryModel: primaryModel.trim() || selectedList[0] || clean,
      models: selectedList,
      modelConfigs: nextConfigs,
    });
  }

  function focusModelContextInput(id: string) {
    setFocusedCtxModel(id);
    if (selectedList.indexOf(id) >= 5) {
      setCtxExpanded(true);
    }
    window.setTimeout(() => {
      const el = ctxInputRefs.current[id];
      el?.focus();
      el?.select();
    }, 30);
  }

  function addManualModel() {
    const parts = manualId
      .split(/[\r\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!parts.length) return;
    const curList = Array.from(selectedSet);
    const nextList = [...curList];
    const nextConfigs = { ...modelConfigs };
    for (const mid of parts) {
      if (!nextList.includes(mid)) nextList.push(mid);
      const cfg = buildConfigFor(mid);
      if (cfg) nextConfigs[mid] = cfg;
    }
    const nextPrimary = primaryModel.trim() || nextList[0] || "";
    setManualId("");
    onChange({ primaryModel: nextPrimary, models: nextList, modelConfigs: nextConfigs });
  }

  const isRegexError =
    filterText.trim().toLowerCase().startsWith("re:") &&
    (() => {
      try {
        new RegExp(filterText.trim().slice(3).trim(), "i");
        return false;
      } catch {
        return true;
      }
    })();

  return (
    <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/35 p-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-[10.5px] font-medium text-tx">
          <span>{tr("启用模型")}</span>
          <span className="rounded-full bg-accent/14 px-1.5 py-0.5 font-mono text-[9.5px] text-accent">
            {tr("已选 {0} 个", selectedSet.size)}
          </span>
          {fetchedModels.length > 0 && (
            <span className="font-mono text-[9.5px] text-tx3">
              / {fetchedModels.length}
            </span>
          )}
        </div>
        <span className="text-[9.5px] text-tx3">
          {tr("点击胶囊多选启用，点星标设为默认模型")}
        </span>
      </div>

      {grouped.length > 0 ? (
        <div className="flex max-h-[220px] flex-col gap-2 overflow-y-auto pr-0.5">
          {grouped.map((grp) => {
            const expanded = Boolean(expandedGroups[grp.name]) || Boolean(filterText.trim());
            const selectedItems = grp.items.filter((i) => i.selected);
            const unselectedItems = grp.items.filter((i) => !i.selected);
            const visibleUnselected = expanded ? unselectedItems : unselectedItems.slice(0, Math.max(0, 3 - Math.min(2, selectedItems.length)));
            const hiddenCount = Math.max(0, unselectedItems.length - visibleUnselected.length);
            const visibleItems = [...selectedItems, ...visibleUnselected];

            return (
              <div key={grp.name} className="flex flex-col gap-1">
                <span className="text-[10px] font-medium text-tx3">{groupDisplayLabel(grp.name)}</span>
                <div className="flex flex-wrap items-center gap-1.5">
                  {visibleItems.map((item) => {
                    const winBadge = fmtWindowBadge(item.contextWindow);
                    return (
                      <div
                        key={item.id}
                        className={`inline-flex max-w-full items-center gap-1 rounded-full border pl-2 pr-1.5 py-0.5 text-[10.5px] transition-colors ${
                          item.selected
                            ? "border-accent/55 bg-accent/14 text-tx"
                            : "border-line bg-panel2/80 text-tx2 hover:border-accent/35 hover:text-tx"
                        }`}
                      >
                        <button
                          type="button"
                          onClick={() => toggleModel(item.id)}
                          title={item.id}
                          className="inline-flex min-w-0 items-center gap-1 text-left"
                        >
                          {item.selected && <Check size={11} strokeWidth={2.2} className="shrink-0 text-accent" />}
                          <span className="max-w-[200px] truncate font-mono text-[10.5px]">
                            {item.label}
                          </span>
                        </button>
                        {item.free && (
                          <span className="rounded bg-emerald-500/18 px-1 py-px text-[9px] font-medium text-emerald-400">
                            {tr("免费")}
                          </span>
                        )}
                        {item.selected ? (
                          <button
                            type="button"
                            onClick={() => focusModelContextInput(item.id)}
                            title={tr("设置 {0} 的上下文长度", item.id)}
                            className={`rounded px-1 py-px font-mono text-[9px] transition-colors ${
                              winBadge
                                ? "bg-bg/70 text-tx2 hover:bg-accent/18 hover:text-accent"
                                : "bg-bg/50 text-tx3 hover:bg-accent/15 hover:text-tx"
                            }`}
                          >
                            {winBadge || tr("自动")}
                          </button>
                        ) : (
                          winBadge && (
                            <span className="rounded bg-bg/70 px-1 py-px font-mono text-[9px] text-tx3">
                              {winBadge}
                            </span>
                          )
                        )}
                        {item.selected && (
                          <button
                            type="button"
                            onClick={() => setPrimary(item.id)}
                            title={item.isPrimary ? tr("当前默认模型") : tr("设为默认模型")}
                            aria-label={item.isPrimary ? tr("当前默认模型") : tr("设为默认模型")}
                            className={`ml-0.5 rounded-full p-0.5 transition-colors ${
                              item.isPrimary
                                ? "text-amber"
                                : "text-tx3/60 hover:text-amber"
                            }`}
                          >
                            <Star size={10} strokeWidth={1.9} fill={item.isPrimary ? "currentColor" : "none"} />
                          </button>
                        )}
                      </div>
                    );
                  })}
                  {hiddenCount > 0 && (
                    <button
                      type="button"
                      onClick={() => setExpandedGroups((prev) => ({ ...prev, [grp.name]: true }))}
                      className="inline-flex items-center rounded-full border border-line bg-panel2/60 px-2.5 py-0.5 text-[10px] text-tx3 hover:border-accent/35 hover:text-tx"
                    >
                      {tr("显示其余 {0} 个", hiddenCount)}
                    </button>
                  )}
                  {expanded && !filterText.trim() && unselectedItems.length > 3 && (
                    <button
                      type="button"
                      onClick={() => setExpandedGroups((prev) => ({ ...prev, [grp.name]: false }))}
                      className="inline-flex items-center rounded-full border border-line bg-panel2/60 px-2 py-0.5 text-[10px] text-tx3 hover:text-tx"
                    >
                      {tr("收起")}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="py-1 text-[10px] text-tx3">
          {filterText.trim()
            ? isRegexError
              ? tr("正则表达式语法无效")
              : tr("没有匹配的模型")
            : tr("点击下方「重新获取模型」自动拉取，或手动输入模型 ID 添加。")}
        </p>
      )}

      {selectedList.length > 0 && (() => {
        const visibleCtxModels = ctxExpanded
          ? selectedList
          : selectedList.filter((mid, idx) => idx < 5 || mid === focusedCtxModel);
        const hiddenCtxCount = Math.max(0, selectedList.length - visibleCtxModels.length);
        return (
          <div className="flex flex-col gap-1.5 rounded-md border border-line bg-bg/50 p-2">
            <div className="flex flex-wrap items-center justify-between gap-1.5 text-[10px]">
              <span className="font-medium text-tx2">{tr("模型上下文长度")}</span>
              <span className="text-[9.5px] text-tx3">{tr("按模型独立绑定（0 = 自动识别）")}</span>
            </div>
            <div className="flex flex-col gap-1">
              {visibleCtxModels.map((mid) => {
                const cfgCtx = Number(modelConfigs[mid]?.context_window ?? 0);
                const catCtx = Number(catalogById.get(mid)?.context_window ?? 0);
                const isPrimary = mid === primaryModel.trim();
                const isHighlighted = focusedCtxModel === mid;
                return (
                  <div
                    key={mid}
                    className={`flex flex-wrap items-center gap-1.5 rounded border px-2 py-1 transition-colors ${
                      isHighlighted
                        ? "border-accent/55 bg-accent/8"
                        : "border-line/70 bg-panel/45"
                    }`}
                  >
                    <span className="flex min-w-0 flex-1 items-center gap-1 font-mono text-[10px] text-tx" title={mid}>
                      {isPrimary && (
                        <Star size={9} strokeWidth={2} fill="currentColor" className="shrink-0 text-amber" />
                      )}
                      <span className="truncate">{mid}</span>
                    </span>
                    <div className="flex shrink-0 items-center gap-0.5">
                      {CONTEXT_PRESETS.map((preset) => {
                        const active = cfgCtx === preset.value;
                        return (
                          <button
                            key={preset.label}
                            type="button"
                            onClick={() => updateModelContextWindow(mid, preset.value)}
                            className={`rounded px-1.5 py-0.5 font-mono text-[9px] transition-colors ${
                              active
                                ? "bg-accent/20 font-medium text-accent"
                                : "bg-panel2/80 text-tx3 hover:text-tx"
                            }`}
                          >
                            {preset.label}
                          </button>
                        );
                      })}
                      <button
                        type="button"
                        onClick={() => updateModelContextWindow(mid, 0)}
                        className={`rounded px-1.5 py-0.5 text-[9px] transition-colors ${
                          cfgCtx <= 0
                            ? "bg-accent/18 font-medium text-accent"
                            : "bg-panel2/80 text-tx3 hover:text-tx"
                        }`}
                      >
                        {tr("自动")}
                      </button>
                    </div>
                    <input
                      ref={(el) => {
                        ctxInputRefs.current[mid] = el;
                      }}
                      type="text"
                      inputMode="numeric"
                      aria-label={tr("{0} 上下文长度", mid)}
                      value={cfgCtx > 0 ? String(cfgCtx) : ""}
                      onFocus={() => setFocusedCtxModel(mid)}
                      onChange={(e) => {
                        const digits = e.target.value.replace(/[^\d]/g, "");
                        updateModelContextWindow(mid, digits === "" ? 0 : Number(digits));
                      }}
                      placeholder={catCtx > 0 ? `${fmtWindowBadge(catCtx)} (auto)` : "0 = auto"}
                      className="h-6 w-[92px] shrink-0 rounded-md border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)] px-1.5 font-mono text-[10px] text-tx outline-none transition-colors focus:border-[var(--jh-brand-line)]"
                    />
                  </div>
                );
              })}
            </div>
            {hiddenCtxCount > 0 && (
              <button
                type="button"
                onClick={() => setCtxExpanded(true)}
                className="self-start text-[9.5px] text-tx3 hover:text-tx"
              >
                {tr("展开其余 {0} 个模型的上下文配置", hiddenCtxCount)}
              </button>
            )}
            {ctxExpanded && selectedList.length > 5 && (
              <button
                type="button"
                onClick={() => setCtxExpanded(false)}
                className="self-start text-[9.5px] text-tx3 hover:text-tx"
              >
                {tr("收起部分模型配置")}
              </button>
            )}
          </div>
        );
      })()}

      <div className="relative">
        <Search size={11} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-tx3" />
        <Input
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
          placeholder={tr("例如 *glm* 或 re:...")}
          aria-label={tr("筛选模型")}
          className="h-7 pl-7 font-mono text-[10.5px]"
        />
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <Input
          value={manualId}
          onChange={(e) => setManualId(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              addManualModel();
            }
          }}
          placeholder={tr("添加模型 ID...")}
          aria-label={tr("添加模型 ID")}
          className="h-7 min-w-[160px] flex-1 font-mono text-[10.5px]"
          autoComplete="off"
        />
        <Button size="sm" onClick={addManualModel} disabled={!manualId.trim()}>
          <Plus size={11} strokeWidth={1.8} />
          {tr("添加模型")}
        </Button>
        <Button size="sm" onClick={onFetch} disabled={fetching || !canFetch}>
          <RefreshCw size={11} strokeWidth={1.8} className={fetching ? "animate-spin" : undefined} />
          {fetching ? tr("获取中…") : tr("重新获取模型")}
        </Button>
      </div>
    </div>
  );
}

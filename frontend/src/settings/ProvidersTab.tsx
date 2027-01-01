import { tr } from "@/i18n";
import { bilingual, useLocale } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, Eye, Gauge, KeyRound, Pencil, Plus, RefreshCw, Scale, Star, Trash2, Zap } from "lucide-react";
import { Button, EmptyState, IconButton, Input, Panel, Pill, Segment, Select, Switch } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { useChatProviders } from "@/stores/chatProviders";
import {
  expandProviderModelOptions,
  filterChatProviders,
  isJudgeOnlyProtocol,
  makeProviderSelectionId,
  providerEnabledModels,
  splitProviderSelection,
} from "@/stores/providersApi";
import { toast } from "@/stores/toast";
import {
  addProviderKeys,
  fetchModels,
  loadProviders,
  loadSystemSettings,
  removeProvider,
  saveProvider,
  saveSystemSettings,
  setDefaultProvider,
  testProvider,
  testYesCaptcha,
  type ProviderInput,
  type ProviderModel,
  type ProviderRow,
  type SystemSettings,
} from "./settingsApi";
import { ProviderModelPicker } from "./ProviderModelPicker";
import { ProviderKeyManager, type DraftKeyItem } from "./ProviderKeyManager";

const PROTOCOLS = [
  { value: "openai_chat", label: "OpenAI Chat" },
  { value: "openai_responses", label: "OpenAI Responses" },
  { value: "anthropic_messages", label: "Anthropic" },
  { value: "gemini_native", label: "Gemini" },
  { value: "typesafe_systemone", label: "TypeSafe" },
];

const EMPTY_FORM: ProviderInput = {
  name: "",
  protocol: "anthropic_messages",
  base_url: "",
  model: "",
  models: [],
  model_configs: {},
  api_key: "",
  max_tokens: 0,
  context_window: 0,
  input_price_per_1m: 0,
  output_price_per_1m: 0,
  is_vision: false,
  vision_model: "",
  is_utility: false,
  utility_model: "",
  is_judge: false,
  judge_model: "",
  reasoning_effort: "",
  reasoning_efforts: [],
};

function fmtWindowShort(tokens?: number): string {
  const n = Number(tokens ?? 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1_000_000) {
    const m = n / 1_000_000;
    return `${Number.isInteger(m) ? m : m.toFixed(1)}M`;
  }
  return `${Math.round(n / 1000)}k`;
}

function protocolLabel(value: string) {
  return PROTOCOLS.find((p) => p.value === value)?.label ?? value;
}

function parseApiKeyLines(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[\r\n,;]+/)) {
    const cleaned = part.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    out.push(cleaned);
  }
  return out;
}

function pickEffectiveVisionId(rows: ProviderRow[]): string {
  const flagged = rows.filter((r) => Boolean(r.is_vision));
  if (!flagged.length) return "";
  // Matches host/state_db.py get_vision_provider(): ORDER BY created_at ASC LIMIT 1.
  const sorted = flagged.slice().sort((a, b) => Number(a.created_at ?? 0) - Number(b.created_at ?? 0));
  return sorted[0].id;
}

function buildRolePatch(
  row: ProviderRow,
  patch: {
    is_vision: boolean;
    vision_model?: string;
    is_utility: boolean;
    utility_model?: string;
    is_judge?: boolean;
    judge_model?: string;
  }
): ProviderInput {
  return {
    id: row.id,
    name: row.name,
    protocol: row.protocol,
    base_url: row.base_url,
    model: row.default_model || row.model,
    models: providerEnabledModels(row),
    model_configs: row.model_configs ?? {},
    is_vision: patch.is_vision,
    vision_model: patch.vision_model !== undefined ? patch.vision_model : (patch.is_vision ? (row.vision_model ?? "") : ""),
    is_utility: patch.is_utility,
    utility_model: patch.utility_model !== undefined ? patch.utility_model : (patch.is_utility ? (row.utility_model ?? "") : ""),
    is_judge: patch.is_judge ?? Boolean(row.is_judge),
    judge_model: patch.judge_model !== undefined ? patch.judge_model : ((patch.is_judge ?? Boolean(row.is_judge)) ? (row.judge_model ?? "") : ""),
    reasoning_effort: row.reasoning_effort ?? "",
    reasoning_efforts: row.reasoning_efforts ?? [],
    max_tokens: row.max_tokens ?? 0,
    context_window: row.context_window ?? 0,
    input_price_per_1m: row.input_price_per_1m ?? 0,
    output_price_per_1m: row.output_price_per_1m ?? 0,
    proxy_url: row.proxy_url ?? "",
    extra_headers: row.extra_headers,
  };
}

export function ProvidersTab() {
  useLocale();
  const [rows, setRows] = useState<ProviderRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [form, setForm] = useState<ProviderInput>(EMPTY_FORM);
  const formModelRef = useRef(form.model);
  formModelRef.current = form.model;
  const [editing, setEditing] = useState<ProviderRow | null>(null);
  const [draftKeys, setDraftKeys] = useState<DraftKeyItem[]>([]);
  const [saving, setSaving] = useState(false);
  const [models, setModels] = useState<ProviderModel[]>([]);
  const [fetchingModels, setFetchingModels] = useState(false);
  const modelRequest = useRef(0);
  const manualMaxTokens = useRef(false);
  const [testingIds, setTestingIds] = useState<Record<string, boolean>>({});
  const [latencies, setLatencies] = useState<Record<string, number>>({});
  const [routingBusy, setRoutingBusy] = useState<"" | "default" | "vision" | "utility" | "judge">("");
  const [ycSettings, setYcSettings] = useState<SystemSettings>({});
  const [ycBase, setYcBase] = useState("");
  const [ycKey, setYcKey] = useState("");
  const [ycLoading, setYcLoading] = useState(true);
  const [ycLoadError, setYcLoadError] = useState(false);
  const [ycSaving, setYcSaving] = useState(false);
  const [ycTesting, setYcTesting] = useState(false);
  const [budgetSteps, setBudgetSteps] = useState("0");
  const [budgetTokens, setBudgetTokens] = useState("0");
  const [budgetCost, setBudgetCost] = useState("0");
  const [budgetSaving, setBudgetSaving] = useState(false);
  const [inPriceDraft, setInPriceDraft] = useState("");
  const [outPriceDraft, setOutPriceDraft] = useState("");
  const ycBaseDirty = useRef(false);
  const ycLoadReq = useRef(0);
  const { confirm, confirmNode } = useConfirm();
  const resetModels = useCallback(() => {
    modelRequest.current += 1;
    setModels([]);
    setFetchingModels(false);
  }, []);
  const closeForm = useCallback(() => {
    resetModels();
    setFormOpen(false);
  }, [resetModels]);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const providers = await loadProviders();
      setRows(providers);
      const validIds = new Set(providers.map((p) => p.id));
      setLatencies((prev) => {
        const keys = Object.keys(prev);
        if (keys.every((id) => validIds.has(id))) return prev;
        const next: Record<string, number> = {};
        for (const id of keys) {
          if (validIds.has(id)) next[id] = prev[id];
        }
        return next;
      });
      useChatProviders.setState({ providers, loadedAt: Date.now() });
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("供应商读取失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const loadYesCaptcha = useCallback(async () => {
    const reqId = ++ycLoadReq.current;
    setYcLoading(true);
    setYcLoadError(false);
    try {
      const settings = await loadSystemSettings();
      if (ycLoadReq.current !== reqId) return;
      setYcSettings(settings);
      if (!ycBaseDirty.current) {
        setYcBase(String(settings.yescaptcha_api_base ?? ""));
      }
      setBudgetSteps(String(Number(settings.default_max_steps_per_run ?? 0) || 0));
      setBudgetTokens(String(Number(settings.default_max_tokens_per_run ?? 0) || 0));
      setBudgetCost(String(Number(settings.default_max_cost_usd_per_run ?? 0) || 0));
    } catch {
      if (ycLoadReq.current !== reqId) return;
      // Keep the YesCaptcha form locked on load failure so an empty input cannot overwrite a saved custom URL.
      setYcLoadError(true);
    } finally {
      if (ycLoadReq.current === reqId) setYcLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadYesCaptcha();
    return () => {
      ycLoadReq.current += 1;
    };
  }, [loadYesCaptcha]);

  const ycUnreadable =
    ycSettings.yescaptcha_key_status === "corrupted" || Boolean(ycSettings.yescaptcha_key_unreadable);
  const ycMismatch = ycSettings.yescaptcha_key_status === "base_mismatch";
  const ycReady = !ycLoading && !ycLoadError;

  async function saveYesCaptcha(clear = false) {
    if (!ycReady) return;
    setYcSaving(true);
    try {
      const res = await saveSystemSettings(
        clear
          ? { clear_yescaptcha_client_key: true }
          : {
              yescaptcha_api_base: ycBase.trim(),
              ...(ycKey.trim() ? { yescaptcha_client_key: ycKey.trim() } : {}),
            }
      );
      ycBaseDirty.current = false;
      setYcSettings(res.settings ?? {});
      setYcBase(String(res.settings?.yescaptcha_api_base ?? ""));
      setYcKey("");
      toast(clear ? tr("已清除 YesCaptcha 密钥") : tr("已保存 YesCaptcha 配置"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setYcSaving(false);
    }
  }

  async function runYesCaptchaTest() {
    if (!ycReady) return;
    setYcTesting(true);
    try {
      const res = await testYesCaptcha({
        api_base: ycBase.trim(),
        ...(ycKey.trim() ? { client_key: ycKey.trim() } : {}),
      });
      toast(
        res.balance === undefined || res.balance === null
          ? tr("YesCaptcha 连通正常")
          : tr("YesCaptcha 连通正常 · 余额 {0}", String(res.balance))
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("连通性测试失败"), true);
    } finally {
      setYcTesting(false);
    }
  }

  async function saveBudgetSettings() {
    if (!ycReady) return;
    const stepsNum = budgetSteps.trim() === "" ? 0 : Number(budgetSteps);
    const tokensNum = budgetTokens.trim() === "" ? 0 : Number(budgetTokens);
    const costNum = budgetCost.trim() === "" ? 0 : Number(budgetCost);
    if (!Number.isFinite(stepsNum) || stepsNum < 0 || !Number.isFinite(tokensNum) || tokensNum < 0 || !Number.isFinite(costNum) || costNum < 0) {
      toast(tr("预算上限必须为非负数字"), true);
      return;
    }
    setBudgetSaving(true);
    try {
      const res = await saveSystemSettings({
        default_max_steps_per_run: Math.max(0, Math.floor(stepsNum)),
        default_max_tokens_per_run: Math.max(0, Math.floor(tokensNum)),
        default_max_cost_usd_per_run: Math.max(0, costNum),
      });
      setYcSettings(res.settings ?? {});
      setBudgetSteps(String(Number(res.settings?.default_max_steps_per_run ?? 0) || 0));
      setBudgetTokens(String(Number(res.settings?.default_max_tokens_per_run ?? 0) || 0));
      setBudgetCost(String(Number(res.settings?.default_max_cost_usd_per_run ?? 0) || 0));
      toast(tr("已保存预算保护配置"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setBudgetSaving(false);
    }
  }

  function openCreate() {
    manualMaxTokens.current = false;
    setEditing(null);
    setDraftKeys([]);
    setForm(EMPTY_FORM);
    setInPriceDraft("");
    setOutPriceDraft("");
    resetModels();
    setFormOpen(true);
  }

  function openEdit(row: ProviderRow) {
    manualMaxTokens.current = false;
    setEditing(row);
    setDraftKeys([]);
    const primaryModel = row.default_model || row.model;
    const hydratedConfigs = row.model_configs ? { ...row.model_configs } : {};
    if (
      primaryModel &&
      row.context_window &&
      row.context_window > 0 &&
      !(hydratedConfigs[primaryModel]?.context_window && hydratedConfigs[primaryModel]!.context_window! > 0)
    ) {
      hydratedConfigs[primaryModel] = {
        ...(hydratedConfigs[primaryModel] ?? {}),
        context_window: row.context_window,
      };
    }
    setForm({
      id: row.id,
      name: row.name,
      protocol: row.protocol,
      base_url: row.base_url,
      model: primaryModel,
      models: providerEnabledModels(row),
      model_configs: hydratedConfigs,
      api_key: "",
      max_tokens: row.max_tokens ?? 0,
      context_window: Number(hydratedConfigs[primaryModel]?.context_window ?? 0),
      input_price_per_1m: row.input_price_per_1m ?? 0,
      output_price_per_1m: row.output_price_per_1m ?? 0,
      is_vision: Boolean(row.is_vision),
      vision_model: row.vision_model ?? "",
      is_utility: Boolean(row.is_utility),
      utility_model: row.utility_model ?? "",
      is_judge: Boolean(row.is_judge),
      judge_model: row.judge_model ?? "",
      reasoning_effort: String(row.reasoning_effort ?? ""),
      reasoning_efforts: Array.isArray(row.reasoning_efforts) ? row.reasoning_efforts : [],
      is_default: Boolean(row.is_default),
      proxy_url: row.proxy_url ?? "",
      extra_headers: row.extra_headers,
    });
    setInPriceDraft(row.input_price_per_1m ? String(row.input_price_per_1m) : "");
    setOutPriceDraft(row.output_price_per_1m ? String(row.output_price_per_1m) : "");
    resetModels();
    setFormOpen(true);
  }

  async function submit() {
    const enabledModels = Array.from(
      new Set([form.model.trim(), ...(form.models ?? []).map((m) => m.trim())].filter(Boolean))
    );
    const primaryModel = form.model.trim() || enabledModels[0] || "";
    if (!form.name.trim() || !form.base_url.trim() || !primaryModel) {
      toast(tr("名称、Base URL 与至少一个模型为必填"), true);
      return;
    }
    const inVal = inPriceDraft.trim() === "" ? 0 : Number(inPriceDraft);
    const outVal = outPriceDraft.trim() === "" ? 0 : Number(outPriceDraft);
    if (!Number.isFinite(inVal) || inVal < 0 || !Number.isFinite(outVal) || outVal < 0) {
      toast(tr("单价必须为非负数字"), true);
      return;
    }
    const draftRawKeys = editing ? parseApiKeyLines(form.api_key ?? "") : draftKeys.map((d) => d.api_key);
    if (endpointChangedOnEdit && draftRawKeys.length === 0) {
      toast(tr("已修改 Base URL 或协议类型，请重新输入 API Key 后再保存"), true);
      return;
    }
    setSaving(true);
    try {
      const judgeOnly = isJudgeOnlyProtocol(form.protocol);
      const primaryCtx = Number(form.model_configs?.[primaryModel]?.context_window ?? 0);
      const saved = await saveProvider({
        ...form,
        model: primaryModel,
        models: judgeOnly ? [primaryModel] : enabledModels,
        model_configs: judgeOnly ? {} : (form.model_configs ?? {}),
        is_default: judgeOnly ? false : form.is_default,
        is_vision: judgeOnly ? false : form.is_vision,
        is_utility: judgeOnly ? false : form.is_utility,
        reasoning_effort: "",
        api_key: editing ? (draftRawKeys[0] ?? "") : "",
        api_keys: editing ? draftRawKeys : [],
        context_window: judgeOnly ? 0 : Math.max(0, Math.floor(primaryCtx)),
        input_price_per_1m: Math.max(0, inVal),
        output_price_per_1m: Math.max(0, outVal),
      });
      const savedId = saved.provider?.id ?? form.id ?? "";
      // For newly created providers, append visual draft keys with all per-key notes/scopes/limits intact.
      if (!editing && savedId && draftKeys.length > 0) {
        await addProviderKeys(savedId, {
          keys: draftKeys.map((d) => ({
            api_key: d.api_key,
            note: d.note,
            enabled: d.enabled,
            is_primary: d.is_primary,
            allowed_models: d.allowed_models,
            max_concurrency: d.max_concurrency,
            balance_note: d.balance_note,
            spend_limit: d.spend_limit,
          })),
        });
      }
      if (savedId) {
        setLatencies((prev) => {
          if (!(savedId in prev)) return prev;
          const next = { ...prev };
          delete next[savedId];
          return next;
        });
      }
      let cleanupFailed = false;
      if (form.is_vision && savedId) {
        const staleVision = rows.filter((r) => Boolean(r.is_vision) && r.id !== savedId);
        for (const stale of staleVision) {
          try {
            await saveProvider(buildRolePatch(stale, { is_vision: false, is_utility: Boolean(stale.is_utility) }));
          } catch {
            cleanupFailed = true;
          }
        }
      }
      if (cleanupFailed) {
        toast(tr("已保存配置，但部分旧视觉标记清理失败，请在模型路由中重新指定"), true);
      } else {
        toast(editing ? tr("已保存修改") : tr("已新增供应商"));
      }
      closeForm();
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setSaving(false);
    }
  }

  async function selectVision(selectionRef: string) {
    if (routingBusy) return;
    setRoutingBusy("vision");
    try {
      const { providerId: targetId, model: targetModel } = splitProviderSelection(selectionRef);
      const prevVision = rows.filter((r) => Boolean(r.is_vision) && r.id !== targetId);
      if (targetId) {
        const target = rows.find((r) => r.id === targetId);
        if (!target) return;
        await saveProvider(
          buildRolePatch(target, {
            is_vision: true,
            vision_model: targetModel,
            is_utility: Boolean(target.is_utility),
          })
        );
        for (const old of prevVision) {
          await saveProvider(buildRolePatch(old, { is_vision: false, is_utility: Boolean(old.is_utility) }));
        }
        await load();
        toast(tr("{0} 已设为视觉辅助模型", targetModel ? `${target.name} · ${targetModel}` : target.name));
      } else {
        for (const old of prevVision) {
          await saveProvider(buildRolePatch(old, { is_vision: false, is_utility: Boolean(old.is_utility) }));
        }
        await load();
        toast(tr("已关闭视觉辅助"));
      }
    } catch (err) {
      await load();
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    } finally {
      setRoutingBusy("");
    }
  }

  async function selectUtility(selectionRef: string) {
    if (routingBusy) return;
    setRoutingBusy("utility");
    try {
      const { providerId: targetId, model: targetModel } = splitProviderSelection(selectionRef);
      if (targetId) {
        const target = rows.find((r) => r.id === targetId);
        if (!target) return;
        await saveProvider(
          buildRolePatch(target, {
            is_vision: Boolean(target.is_vision),
            is_utility: true,
            utility_model: targetModel,
          })
        );
        await load();
        toast(tr("{0} 已设为轻量辅助模型（承接压缩与摘要）", targetModel ? `${target.name} · ${targetModel}` : target.name));
      } else {
        const activeUtils = rows.filter((r) => Boolean(r.is_utility));
        for (const old of activeUtils) {
          await saveProvider(buildRolePatch(old, { is_vision: Boolean(old.is_vision), is_utility: false }));
        }
        await load();
        toast(tr("已关闭轻量辅助（将跟随主模型）"));
      }
    } catch (err) {
      await load();
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    } finally {
      setRoutingBusy("");
    }
  }

  async function selectJudge(selectionRef: string) {
    if (routingBusy) return;
    setRoutingBusy("judge");
    try {
      const { providerId: targetId, model: targetModel } = splitProviderSelection(selectionRef);
      if (targetId) {
        const target = rows.find((r) => r.id === targetId);
        if (!target) return;
        await saveProvider(
          buildRolePatch(target, {
            is_vision: Boolean(target.is_vision),
            is_utility: Boolean(target.is_utility),
            is_judge: true,
            judge_model: targetModel,
          })
        );
        await load();
        toast(tr("{0} 已设为判断模型（验证码决策）", targetModel ? `${target.name} · ${targetModel}` : target.name));
      } else {
        const activeJudges = rows.filter((r) => Boolean(r.is_judge));
        for (const old of activeJudges) {
          await saveProvider(
            buildRolePatch(old, {
              is_vision: Boolean(old.is_vision),
              is_utility: Boolean(old.is_utility),
              is_judge: false,
            })
          );
        }
        await load();
        toast(tr("已关闭判断模型"));
      }
    } catch (err) {
      await load();
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    } finally {
      setRoutingBusy("");
    }
  }

  async function runTest(row: ProviderRow) {
    setTestingIds((prev) => ({ ...prev, [row.id]: true }));
    try {
      const res = await testProvider(row.id);
      if (typeof res.latency_ms === "number" && res.latency_ms > 0) {
        const latency = Math.round(res.latency_ms);
        setLatencies((prev) => ({ ...prev, [row.id]: latency }));
      }
      const latency = res.latency_ms ? ` · ${Math.round(res.latency_ms)}ms` : "";
      const backfilled =
        !(row.context_window && row.context_window > 0) && res.provider?.context_window && res.provider.context_window > 0
          ? ` · ${tr("已自动同步窗口 {0}", fmtWindowShort(res.provider.context_window))}`
          : "";
      toast(tr("{0} 连通正常{1}", row.name, `${latency}${backfilled}`));
      void load();
    } catch (err) {
      setLatencies((prev) => {
        if (!(row.id in prev)) return prev;
        const next = { ...prev };
        delete next[row.id];
        return next;
      });
      toast(err instanceof Error ? err.message : tr("连通性测试失败"), true);
      void load();
    } finally {
      setTestingIds((prev) => {
        if (!prev[row.id]) return prev;
        const next = { ...prev };
        delete next[row.id];
        return next;
      });
    }
  }

  async function makeDefault(row: ProviderRow, model?: string) {
    if (routingBusy) return;
    setRoutingBusy("default");
    try {
      await setDefaultProvider(row.id, model);
      useChatProviders.getState().select("");
      await load();
      toast(tr("已将 {0} 设为默认模型", model ? `${row.name} · ${model}` : row.name));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    } finally {
      setRoutingBusy("");
    }
  }

  function changeModel(model: string) {
    if (form.model.trim() === model.trim()) {
      setForm({ ...form, model });
      return;
    }
    manualMaxTokens.current = false;
    const found = models.find((item) => item.id === model.trim());
    const limit = found?.max_output_tokens;
    const efforts = found?.reasoning_efforts ?? [];
    const currentEffort = String(form.reasoning_effort ?? "").trim().toLowerCase();
    const nextEffort = efforts.includes(currentEffort) ? currentEffort : "";
    setForm({
      ...form,
      model,
      max_tokens: limit ?? 0,
      reasoning_efforts: efforts,
      reasoning_effort: nextEffort,
    });
  }

  async function doFetchModels() {
    if (!form.base_url.trim()) return;
    const request = ++modelRequest.current;
    setFetchingModels(true);
    const parsedKeys = editing
      ? parseApiKeyLines(form.api_key ?? "")
      : draftKeys.map((d) => d.api_key).filter(Boolean);
    try {
      const res = await fetchModels({
        id: form.id,
        protocol: form.protocol,
        base_url: form.base_url.trim(),
        api_key: parsedKeys[0] ?? "",
        api_keys: parsedKeys,
      });
      if (request !== modelRequest.current) return;
      const catalog = res.models ?? [];
      setModels(catalog);
      const byId = new Map(catalog.map((m) => [m.id, m]));
      setForm((current) => {
        const nextConfigs = { ...(current.model_configs ?? {}) };
        const activeModels = Array.from(
          new Set([current.model.trim(), ...(current.models ?? []).map((m) => m.trim())].filter(Boolean))
        );
        for (const mid of activeModels) {
          const cat = byId.get(mid);
          if (!cat) continue;
          const prevCfg = { ...(nextConfigs[mid] ?? {}) };
          if (!(prevCfg.context_window && prevCfg.context_window > 0) && cat.context_window && cat.context_window > 0) {
            prevCfg.context_window = cat.context_window;
          }
          if (!(prevCfg.max_output_tokens && prevCfg.max_output_tokens > 0) && cat.max_output_tokens) {
            prevCfg.max_output_tokens = cat.max_output_tokens;
          }
          if ((!prevCfg.reasoning_efforts || !prevCfg.reasoning_efforts.length) && cat.reasoning_efforts?.length) {
            prevCfg.reasoning_efforts = cat.reasoning_efforts;
          }
          if (!prevCfg.label && cat.label && cat.label !== mid) {
            prevCfg.label = cat.label;
          }
          if (Object.keys(prevCfg).length > 0) {
            nextConfigs[mid] = prevCfg;
          }
        }
        const matched = byId.get(formModelRef.current.trim());
        const efforts = matched?.reasoning_efforts ?? current.reasoning_efforts ?? [];
        const currentEffort = String(current.reasoning_effort ?? "").trim().toLowerCase();
        return {
          ...current,
          model_configs: nextConfigs,
          max_tokens:
            !manualMaxTokens.current && matched?.max_output_tokens
              ? matched.max_output_tokens
              : current.max_tokens,
          context_window: Number(nextConfigs[current.model.trim()]?.context_window ?? 0),
          reasoning_efforts: efforts,
          reasoning_effort:
            efforts.length === 0
              ? currentEffort
              : efforts.includes(currentEffort)
                ? currentEffort
                : "",
        };
      });
      toast(tr("拉到 {0} 个模型", catalog.length));
    } catch (err) {
      if (request !== modelRequest.current) return;
      toast(err instanceof Error ? err.message : tr("拉取模型失败"), true);
    } finally {
      if (request === modelRequest.current) setFetchingModels(false);
    }
  }

  async function doRemove(row: ProviderRow) {
    const ok = await confirm({
      title: tr("删除供应商 {0}？", row.name),
      text: tr("正在运行的会话不会中断，但后续新任务将无法再选到该供应商。"),
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      await removeProvider(row.id);
      setLatencies((prev) => {
        if (!(row.id in prev)) return prev;
        const next = { ...prev };
        delete next[row.id];
        return next;
      });
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  const chatRows = useMemo(() => filterChatProviders(rows), [rows]);
  const defaultProviderRow = useMemo(() => chatRows.find((r) => Boolean(r.is_default)), [chatRows]);
  const defaultProviderSelection = useMemo(
    () => (defaultProviderRow ? defaultProviderRow.id : ""),
    [defaultProviderRow]
  );
  const visionFlaggedRows = useMemo(() => chatRows.filter((r) => Boolean(r.is_vision)), [chatRows]);
  const activeVisionId = useMemo(() => pickEffectiveVisionId(chatRows), [chatRows]);
  const activeVisionRow = useMemo(
    () => chatRows.find((r) => r.id === activeVisionId),
    [chatRows, activeVisionId]
  );
  const activeVisionName = activeVisionRow?.name ?? "";
  const activeVisionSelection = useMemo(
    () =>
      activeVisionRow
        ? makeProviderSelectionId(activeVisionRow.id, activeVisionRow.vision_model, activeVisionRow.default_model || activeVisionRow.model)
        : "",
    [activeVisionRow]
  );
  const activeUtilityRow = useMemo(
    () => chatRows.find((r) => Boolean(r.is_utility)),
    [chatRows]
  );
  const activeUtilityId = activeUtilityRow?.id ?? "";
  const activeUtilitySelection = useMemo(
    () =>
      activeUtilityRow
        ? makeProviderSelectionId(activeUtilityRow.id, activeUtilityRow.utility_model, activeUtilityRow.default_model || activeUtilityRow.model)
        : "",
    [activeUtilityRow]
  );
  const activeJudgeRow = useMemo(
    () => rows.find((r) => Boolean(r.is_judge)),
    [rows]
  );
  const activeJudgeId = activeJudgeRow?.id ?? "";
  const activeJudgeSelection = useMemo(
    () =>
      activeJudgeRow
        ? makeProviderSelectionId(activeJudgeRow.id, activeJudgeRow.judge_model, activeJudgeRow.default_model || activeJudgeRow.model)
        : "",
    [activeJudgeRow]
  );
  const chatProviderSelectOptions = useMemo(
    () =>
      expandProviderModelOptions(chatRows).map((opt) => ({
        value: opt.selectionId,
        label: opt.hasApiKey ? `${opt.providerName} · ${opt.model}` : `${opt.providerName} · ${opt.model} (${tr("缺少密钥")})`,
      })),
    [chatRows]
  );
  const providerSelectOptions = useMemo(
    () =>
      expandProviderModelOptions(rows).map((opt) => ({
        value: opt.selectionId,
        label: opt.hasApiKey ? `${opt.providerName} · ${opt.model}` : `${opt.providerName} · ${opt.model} (${tr("缺少密钥")})`,
      })),
    [rows]
  );
  const visionSelectOptions = useMemo(
    () => [{ value: "", label: tr("不启用") }, ...chatProviderSelectOptions],
    [chatProviderSelectOptions]
  );
  const utilitySelectOptions = useMemo(
    () => [{ value: "", label: tr("不启用（跟随主模型）") }, ...chatProviderSelectOptions],
    [chatProviderSelectOptions]
  );
  const judgeSelectOptions = useMemo(
    () => [{ value: "", label: tr("不启用") }, ...providerSelectOptions],
    [providerSelectOptions]
  );
  const isJudgeOnlyForm = isJudgeOnlyProtocol(form.protocol);
  const endpointChangedOnEdit = Boolean(
    editing &&
      (editing.has_api_key || (editing.key_count ?? 0) > 0) &&
      (form.base_url.trim().replace(/\/+$/, "") !== editing.base_url.trim().replace(/\/+$/, "") ||
        form.protocol !== editing.protocol)
  );
  const configuredCount = rows.filter((r) => r.has_api_key).length;

  return (
    <div className="flex flex-col gap-2.5">
      <div className="flex flex-wrap items-center gap-2 px-0.5">
        <KeyRound size={14} strokeWidth={1.7} className="shrink-0 text-[var(--jh-brand)]" />
        <span className="text-[12px] font-semibold">{tr("模型配置")}</span>
        <Pill tone={rows.length > 0 && configuredCount === rows.length ? "ok" : configuredCount > 0 ? "accent" : "idle"}>
          {bilingual(`${configuredCount}/${rows.length} 已配置密钥`, `${configuredCount}/${rows.length} keys configured`)}
        </Pill>
        <span className="flex-1" />
        <Button size="sm" onClick={() => void load()} disabled={loading}>
          <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
          {tr("刷新")}
        </Button>
        <Button size="sm" variant="primary" onClick={openCreate}>
          <Plus size={12} strokeWidth={1.7} />
          {tr("新增供应商")}
        </Button>
      </div>

      <div className="grid gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
        <div className="jh-surface flex min-w-0 flex-col gap-2 rounded-[11px] p-3">
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px] font-medium text-tx">
            <Star size={12} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
            {tr("主模型")}
          </span>
          <Select
            value={defaultProviderSelection}
            disabled={!chatRows.length || Boolean(routingBusy)}
            options={chatProviderSelectOptions}
            placeholder={chatRows.length ? tr("选择模型") : tr("请先新增供应商")}
            ariaLabel={tr("主模型")}
            searchable
            onChange={(nextRef) => {
              if (!nextRef || nextRef === defaultProviderSelection) return;
              const { providerId: pid, model: m } = splitProviderSelection(nextRef);
              const target = chatRows.find((r) => r.id === pid);
              if (target) void makeDefault(target, m);
            }}
          />
        </div>

        <div className="jh-surface flex min-w-0 flex-col gap-2 rounded-[11px] p-3">
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px] font-medium text-tx">
            <Eye size={12} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
            {tr("视觉辅助")}
          </span>
          <Select
            value={activeVisionSelection}
            disabled={!chatRows.length || Boolean(routingBusy)}
            options={visionSelectOptions}
            placeholder={chatRows.length ? tr("不启用") : tr("请先新增供应商")}
            ariaLabel={tr("视觉辅助")}
            searchable
            onChange={(nextRef) => {
              if (nextRef === activeVisionSelection && visionFlaggedRows.length <= 1) return;
              void selectVision(nextRef);
            }}
          />
          {visionFlaggedRows.length > 1 && (
            <p className="text-[9.5px] leading-relaxed text-amber">
              {tr("检测到 {0} 个旧视觉标记，当前仅 {1} 生效；重新选择可自动清理。", visionFlaggedRows.length, activeVisionName)}
            </p>
          )}
        </div>

        <div className="jh-surface flex min-w-0 flex-col gap-2 rounded-[11px] p-3">
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px] font-medium text-tx">
            <Zap size={12} strokeWidth={1.8} className="text-teal" aria-hidden="true" />
            {tr("轻量辅助")}
          </span>
          <Select
            value={activeUtilitySelection}
            disabled={!chatRows.length || Boolean(routingBusy)}
            options={utilitySelectOptions}
            placeholder={chatRows.length ? tr("不启用（跟随主模型）") : tr("请先新增供应商")}
            ariaLabel={tr("轻量辅助")}
            searchable
            onChange={(nextRef) => {
              if (nextRef === activeUtilitySelection) return;
              void selectUtility(nextRef);
            }}
          />
        </div>

        <div className="jh-surface flex min-w-0 flex-col gap-2 rounded-[11px] p-3">
          <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px] font-medium text-tx">
            <Scale size={12} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
            {tr("判断模型")}
          </span>
          <Select
            value={activeJudgeSelection}
            disabled={!rows.length || Boolean(routingBusy)}
            options={judgeSelectOptions}
            placeholder={rows.length ? tr("不启用") : tr("请先新增供应商")}
            ariaLabel={tr("判断模型")}
            searchable
            onChange={(nextRef) => {
              if (nextRef === activeJudgeSelection) return;
              void selectJudge(nextRef);
            }}
          />
        </div>
      </div>

      <Panel
        title={tr("供应商列表")}
        extra={<span className="font-mono">OpenAI · Anthropic · Gemini · TypeSafe</span>}
        bodyClassName="p-0"
      >
        {error && (
          <p role="alert" className="border-b border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}
        <p className="px-2.5 py-1 text-[10px] text-tx3 min-[1140px]:hidden">{tr("左右滑动查看模型和操作")}</p>
        <div className="overflow-x-auto">
        <table className="w-full min-w-[940px] table-fixed border-collapse text-left">
          <thead>
            <tr className="whitespace-nowrap">
              {[
                [tr("供应商"), "25%", "text-left"],
                [tr("默认模型"), "21%", "text-left"],
                [tr("上下文 / 单价"), "17%", "text-left"],
                [tr("状态"), "15%", "text-left"],
                [tr("操作"), "22%", "text-right"],
              ].map(([label, w, align]) => (
                <th
                  key={label}
                  style={{ width: w }}
                  className={`h-9 whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-2.5 text-[10px] font-semibold tracking-wide text-tx3 ${align}`}
                >
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const judgeOnly = isJudgeOnlyProtocol(row.protocol);
              const effWin = judgeOnly
                ? undefined
                : row.context_window && row.context_window > 0
                  ? row.context_window
                  : row.resolved_context_window;
              const isExplicit = Boolean(!judgeOnly && row.context_window && row.context_window > 0);
              const winSuffix = !effWin
                ? ""
                : isExplicit
                  ? ""
                  : row.context_window_estimated
                    ? ` (${tr("估算")})`
                    : ` (${tr("自动")})`;
              const efforts = row.reasoning_efforts ?? [];
              const inPrice = Number(row.input_price_per_1m ?? 0);
              const outPrice = Number(row.output_price_per_1m ?? 0);
              const priceText = inPrice > 0 || outPrice > 0 ? `$${inPrice} / $${outPrice}` : "—";
              const latency = latencies[row.id];
              const isTesting = Boolean(testingIds[row.id]);
              return (
              <tr key={row.id} className="border-b border-line last:border-0 hover:bg-accent/6">
                <td className="px-2.5 py-2.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="truncate text-[11.5px] font-medium text-tx" title={row.name}>
                      {row.name}
                    </span>
                    {row.is_default && <Pill tone="accent">{tr("默认")}</Pill>}
                    {row.id === activeVisionId && (
                      <Pill tone="idle" className="text-tx2">
                        <Eye size={10} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
                        {tr("视觉")}
                      </Pill>
                    )}
                    {row.id === activeUtilityId && (
                      <Pill tone="idle" className="text-tx2">
                        <Zap size={10} strokeWidth={1.8} className="text-teal" aria-hidden="true" />
                        {tr("轻量")}
                      </Pill>
                    )}
                    {row.id === activeJudgeId && (
                      <Pill tone="idle" className="text-tx2">
                        <Scale size={10} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
                        {tr("判断")}
                      </Pill>
                    )}
                  </div>
                  <div className="mt-0.5 truncate font-mono text-[9.5px] text-tx3" title={row.base_url}>
                    {row.base_url}
                  </div>
                </td>
                <td className="px-2.5 py-2.5">
                  <div className="flex items-center gap-1.5">
                    <span className="min-w-0 truncate font-mono text-[10.5px] text-tx" title={row.model}>
                      {row.model}
                    </span>
                    {providerEnabledModels(row).length > 1 && (
                      <span
                        className="shrink-0 rounded-full border border-accent/40 bg-accent/12 px-1.5 py-px font-mono text-[9px] text-accent"
                        title={providerEnabledModels(row).join("\n")}
                      >
                        +{providerEnabledModels(row).length - 1}
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[9.5px] text-tx3">
                    <span className="truncate">{protocolLabel(row.protocol)}</span>
                    {!judgeOnly && efforts.length > 0 && (
                      <span
                        className="rounded border border-line bg-elev px-1 py-px text-[9px] text-tx2"
                        title={efforts.join(" / ")}
                      >
                        {tr("{0} 档思考", efforts.length)}
                      </span>
                    )}
                  </div>
                </td>
                <td className="px-2.5 py-2.5">
                  {(() => {
                    const enabledList = providerEnabledModels(row);
                    const multiCtxTip =
                      !judgeOnly && enabledList.length > 1
                        ? enabledList
                            .map((mid) => {
                              const mc = row.model_configs?.[mid]?.context_window;
                              const fallback = mid === (row.default_model || row.model) ? effWin : 0;
                              const w = mc && mc > 0 ? fmtWindowShort(mc) : fallback ? `${fmtWindowShort(fallback)} (${tr("自动")})` : tr("自动");
                              return `${mid}: ${w}`;
                            })
                            .join("\n")
                        : undefined;
                    return (
                      <>
                        <div className="whitespace-nowrap font-mono text-[10.5px] tabular-nums text-tx2" title={multiCtxTip}>
                          {effWin ? `${fmtWindowShort(effWin)}${winSuffix}` : priceText !== "—" ? "—" : <span className="text-tx3/60">—</span>}
                          {!judgeOnly && enabledList.length > 1 && (
                            <span className="ml-1 font-sans text-[9px] text-tx3">{tr("按模型")}</span>
                          )}
                        </div>
                        {((effWin ?? 0) > 0 || priceText !== "—") && (
                          <div className="mt-0.5 whitespace-nowrap font-mono text-[9.5px] tabular-nums text-tx3">
                            {priceText}
                          </div>
                        )}
                      </>
                    );
                  })()}
                </td>
                <td className="overflow-hidden px-2.5 py-2.5">
                  <div className="flex flex-wrap items-center gap-1">
                    {(row.key_count ?? 0) > 1 ? (() => {
                      const kc = row.key_count ?? 0;
                      const health = row.key_pool_health;
                      const cooling = health?.cooling ?? 0;
                      const healthy = health?.healthy ?? kc;
                      const tone = cooling <= 0 ? "ok" : healthy > 0 ? "warn" : "err";
                      const label =
                        cooling <= 0
                          ? tr("{0} 个 Key 轮询", kc)
                          : healthy > 0
                            ? tr("{0}/{1} Key 可用", healthy, kc)
                            : tr("0/{0} Key 冷却中", kc);
                      const tip = [
                        cooling > 0 ? tr("当前 {0} 个可用 · {1} 个冷却中", healthy, cooling) : "",
                        row.masked_api_keys?.join("\n") || row.masked_api_key || "",
                      ]
                        .filter(Boolean)
                        .join("\n");
                      return (
                        <button
                          type="button"
                          onClick={() => openEdit(row)}
                          className="inline-flex max-w-full text-left"
                          title={tip || tr("点击可视化管理密钥池")}
                        >
                          <Pill tone={tone} className="max-w-full overflow-hidden hover:brightness-110">
                            <span className="truncate">{label}</span>
                          </Pill>
                        </button>
                      );
                    })() : (
                      <button type="button" onClick={() => openEdit(row)} className="inline-flex max-w-full text-left">
                        <Pill tone={row.has_api_key ? "ok" : "warn"} className="max-w-full overflow-hidden hover:brightness-110">
                          <span className="truncate">{row.has_api_key ? tr("已配置密钥") : tr("缺少密钥")}</span>
                        </Pill>
                      </button>
                    )}
                    {latency ? (
                      <Pill tone="ok" className="max-w-full overflow-hidden font-mono tabular-nums">
                        <Activity size={10} strokeWidth={2} className="shrink-0" aria-hidden="true" />
                        <span className="truncate">{latency}ms</span>
                      </Pill>
                    ) : null}
                  </div>
                </td>
                <td className="px-2.5 py-2.5">
                  <div className="flex items-center justify-end gap-0.5">
                    <Button
                      size="sm"
                      onClick={() => void runTest(row)}
                      disabled={isTesting}
                      title={tr("测试连通性 {0}", row.name)}
                      className="h-6 px-1.5 text-[10px]"
                    >
                      <Gauge
                        size={12}
                        strokeWidth={1.7}
                        className={isTesting ? "animate-pulse" : undefined}
                      />
                      <span className="whitespace-nowrap">{isTesting ? tr("测试中…") : tr("测连通")}</span>
                    </Button>
                    <IconButton
                      size="sm"
                      label={
                        judgeOnly
                          ? tr("{0} 仅支持作为判断模型", row.name)
                          : row.is_default
                            ? tr("{0} 是默认模型", row.name)
                            : tr("将 {0} 设为默认模型", row.name)
                      }
                      aria-pressed={Boolean(row.is_default)}
                      disabled={Boolean(routingBusy) || Boolean(row.is_default) || judgeOnly}
                      onClick={() => void makeDefault(row)}
                      className={row.is_default ? "text-accent" : undefined}
                    >
                      <Star size={13} strokeWidth={1.7} fill={row.is_default ? "currentColor" : "none"} />
                    </IconButton>
                    <IconButton size="sm" label={tr("编辑 {0}", row.name)} onClick={() => openEdit(row)}>
                      <Pencil size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton
                      size="sm"
                      label={tr("删除 {0}", row.name)}
                      onClick={() => void doRemove(row)}
                      className="hover:bg-danger/12 hover:text-danger"
                    >
                      <Trash2 size={13} strokeWidth={1.7} />
                    </IconButton>
                  </div>
                </td>
              </tr>
              );
            })}
            {!rows.length && (
              <tr>
                <td colSpan={5}>
                  {loading ? (
                    <div className="py-8 text-center text-[11px] text-tx3">{tr("正在读取供应商…")}</div>
                  ) : (
                    <EmptyState icon={Gauge} title={tr("还没有配置模型供应商")} desc={tr("添加一个 OpenAI 兼容或 Anthropic 端点后即可开始对话。")}>
                      <Button size="sm" onClick={openCreate}>
                        {tr("新增供应商")}
                      </Button>
                    </EmptyState>
                  )}
                </td>
              </tr>
            )}
          </tbody>
        </table>
        </div>
        <div className="border-t border-line px-2.5 py-2 text-[9.5px] text-tx3">
          {tr("请求不携带 temperature；max_tokens 由每个供应商单独配置。模型路由可在上方角色卡中切换。")}
        </div>
      </Panel>

      <div className="grid items-stretch gap-2.5 lg:grid-cols-2">
      <Panel
        className="flex h-full flex-col"
        bodyClassName="flex-1"
        title={tr("预算保护")}
        extra={
          <div className="flex items-center gap-1.5">
            {ycLoadError && (
              <Button size="sm" onClick={() => void loadYesCaptcha()} disabled={ycLoading}>
                {tr("重试")}
              </Button>
            )}
            <Button size="sm" variant="primary" onClick={() => void saveBudgetSettings()} disabled={!ycReady || budgetSaving}>
              {budgetSaving ? tr("保存中…") : tr("保存")}
            </Button>
          </div>
        }
      >
        <div className="flex flex-col gap-2">
          {ycLoadError && (
            <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[10.5px] text-danger">
              {tr("系统配置读取失败，预算配置已锁定，请点击重试。")}
            </div>
          )}
          <p className="text-[10px] leading-relaxed text-tx3">
            {tr("为每轮任务设置执行步数、累计 Token 与估算费用上限（0 表示不限制）。触及上限时将自动暂停，发送「继续」即可扩展预算续跑。")}
          </p>
          <div className="grid gap-2 sm:grid-cols-3">
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("最大执行步数")}
              <Input
                type="text"
                inputMode="numeric"
                disabled={!ycReady || budgetSaving}
                value={budgetSteps}
                onChange={(event) => setBudgetSteps(event.target.value.replace(/[^\d]/g, ""))}
                placeholder="0"
                className="font-mono"
              />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("最大累计 Token")}
              <Input
                type="text"
                inputMode="numeric"
                disabled={!ycReady || budgetSaving}
                value={budgetTokens}
                onChange={(event) => setBudgetTokens(event.target.value.replace(/[^\d]/g, ""))}
                placeholder="0"
                className="font-mono"
              />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("最大估算费用（USD）")}
              <Input
                type="text"
                inputMode="decimal"
                disabled={!ycReady || budgetSaving}
                value={budgetCost}
                onChange={(event) => setBudgetCost(event.target.value.replace(/[^\d.]/g, ""))}
                placeholder="0"
                className="font-mono"
              />
            </label>
          </div>
        </div>
      </Panel>

      <Panel
        className="flex h-full flex-col"
        bodyClassName="flex-1"
        title={
          <span className="inline-flex items-center gap-2">
            <span>{tr("YesCaptcha 辅助")}</span>
            {ycLoading ? (
              <Pill tone="idle">{tr("正在读取配置…")}</Pill>
            ) : ycLoadError ? (
              <Pill tone="err">{tr("读取配置失败，请重试")}</Pill>
            ) : ycUnreadable ? (
              <Pill tone="err">{tr("已保存但无法解密")}</Pill>
            ) : ycMismatch ? (
              <Pill tone="warn">{tr("密钥与当前地址不匹配")}</Pill>
            ) : (
              <Pill tone={ycSettings.has_yescaptcha_key ? "ok" : "warn"}>
                {ycSettings.has_yescaptcha_key ? tr("已配置密钥") : tr("缺少密钥")}
              </Pill>
            )}
          </span>
        }
        extra={
          <span className="flex items-center gap-1.5">
            {ycLoadError ? (
              <Button size="sm" onClick={() => void loadYesCaptcha()} disabled={ycLoading}>
                {tr("重新加载")}
              </Button>
            ) : (
              <>
                {ycReady && (ycSettings.has_yescaptcha_key || ycUnreadable || ycMismatch) && (
                  <IconButton
                    size="sm"
                    label={tr("清除密钥")}
                    onClick={() => void saveYesCaptcha(true)}
                    disabled={ycSaving}
                    className="hover:bg-danger/12 hover:text-danger"
                  >
                    <Trash2 size={12} strokeWidth={1.7} />
                  </IconButton>
                )}
                <Button
                  size="sm"
                  onClick={() => void runYesCaptchaTest()}
                  disabled={!ycReady || ycTesting || (!ycSettings.has_yescaptcha_key && !ycKey.trim())}
                >
                  <Gauge size={12} strokeWidth={1.7} className={ycTesting ? "animate-pulse" : undefined} />
                  {tr("测试连通性")}
                </Button>
                <Button size="sm" variant="primary" onClick={() => void saveYesCaptcha()} disabled={!ycReady || ycSaving}>
                  {ycSaving ? tr("保存中…") : tr("保存")}
                </Button>
              </>
            )}
          </span>
        }
      >
        <div className="flex flex-col gap-2">
          <p className="text-[10px] leading-relaxed text-tx3">
            {tr("外部验证码求解服务。仅在本地驱动与视觉模型都失败时作为兜底，token 注入后仍以站点自身校验为准。密钥只保存在本机密文中。")}
          </p>
          <div className="grid gap-2 sm:grid-cols-2">
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              API Base
              <Input
                value={ycBase}
                disabled={!ycReady || ycSaving}
                onChange={(event) => {
                  ycBaseDirty.current = true;
                  setYcBase(event.target.value);
                }}
                placeholder={ycLoading ? tr("正在读取配置…") : "https://api.yescaptcha.com"}
                className="font-mono"
              />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              clientKey
              <Input
                type="password"
                autoComplete="new-password"
                value={ycKey}
                disabled={!ycReady || ycSaving}
                onChange={(event) => setYcKey(event.target.value)}
                placeholder={
                  ycLoading
                    ? tr("正在读取配置…")
                    : ycUnreadable
                      ? tr("原密钥无法解密，请重新填写或清除")
                      : ycMismatch
                        ? tr("原密钥仅绑定原地址，请重新填写或清除")
                        : ycSettings.has_yescaptcha_key
                          ? ycSettings.masked_yescaptcha_key || tr("已保存，留空不修改")
                          : tr("填写 YesCaptcha clientKey")
                }
              />
            </label>
          </div>
          {ycReady && ycMismatch && ycSettings.yescaptcha_key_bound_base && (
            <div className="text-[10px] text-amber">
              {tr("原密钥绑定于 {0}，请恢复原地址、重新填写密钥或清除", ycSettings.yescaptcha_key_bound_base)}
            </div>
          )}
        </div>
      </Panel>
      </div>

      <Dialog
        open={formOpen}
        onClose={closeForm}
        title={editing ? tr("编辑 {0}", editing.name) : tr("新增供应商")}
        description={tr("密钥只保存在本机密文中；支持单供应商多模型与可视化多 Key 池管理。")}
        width={680}
        footer={
          <>
            <Button size="sm" onClick={closeForm}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => void submit()} disabled={saving}>
              {saving ? tr("保存中…") : tr("保存")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2.5">
          <div className="grid gap-2 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              {tr("显示名称")}
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="anthropic" />
            </label>
            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              Base URL
              <Input
                value={form.base_url}
                onChange={(event) => {
                  resetModels();
                  setForm({ ...form, base_url: event.target.value, reasoning_efforts: [], reasoning_effort: "" });
                }}
                placeholder={isJudgeOnlyForm ? "https://api.typesafe.ai" : "https://api.openai.com/v1"}
                className="font-mono"
              />
            </label>
          </div>
          <div className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("协议")}
            <Segment
              value={form.protocol}
              onChange={(protocol) => {
                if (protocol === form.protocol) return;
                resetModels();
                if (isJudgeOnlyProtocol(protocol)) {
                  setForm({
                    ...form,
                    protocol,
                    base_url: form.base_url.trim() ? form.base_url : "https://api.typesafe.ai",
                    model: form.model.trim() ? form.model : "jev-latest",
                    models: [form.model.trim() || "jev-latest"],
                    is_default: false,
                    is_vision: false,
                    is_utility: false,
                    is_judge: editing ? Boolean(form.is_judge) : true,
                    reasoning_efforts: [],
                    reasoning_effort: "",
                  });
                  return;
                }
                setForm({ ...form, protocol, reasoning_efforts: [], reasoning_effort: "" });
              }}
              options={PROTOCOLS}
              className="flex-wrap"
            />
          </div>
          {isJudgeOnlyForm ? (
            <>
              <p className="rounded-md border border-line bg-bg/40 px-2.5 py-1.5 text-[10px] leading-relaxed text-tx3">
                {tr("TypeSafe 仅支持作为判断模型，默认端点为 https://api.typesafe.ai，模型 ID 默认为 jev-latest。")}
              </p>
              <label className="flex min-w-0 flex-1 flex-col gap-1 text-[10px] text-tx3">
                {tr("模型")}
                <Input
                  value={form.model}
                  onChange={(event) => changeModel(event.target.value)}
                  placeholder="jev-latest"
                  className="font-mono"
                  autoComplete="off"
                />
              </label>
            </>
          ) : (
            <ProviderModelPicker
              primaryModel={form.model}
              selectedModels={form.models ?? []}
              modelConfigs={form.model_configs ?? {}}
              fetchedModels={models}
              fetching={fetchingModels}
              canFetch={Boolean(form.base_url.trim())}
              onFetch={() => void doFetchModels()}
              onChange={({ primaryModel, models: nextModels, modelConfigs }) => {
                const prevPrimary = form.model.trim();
                const cfg = modelConfigs[primaryModel];
                if (primaryModel !== prevPrimary) {
                  manualMaxTokens.current = false;
                }
                setForm((cur) => ({
                  ...cur,
                  model: primaryModel,
                  models: nextModels,
                  model_configs: modelConfigs,
                  context_window: Number(cfg?.context_window ?? 0),
                  ...(primaryModel !== prevPrimary && cfg?.max_output_tokens
                    ? { max_tokens: cfg.max_output_tokens }
                    : {}),
                  ...(cfg?.reasoning_efforts?.length
                    ? { reasoning_efforts: cfg.reasoning_efforts }
                    : {}),
                }));
              }}
            />
          )}

          <ProviderKeyManager
            providerId={editing?.id}
            availableModels={Array.from(
              new Set([form.model.trim(), ...(form.models ?? []).map((m) => m.trim())].filter(Boolean))
            )}
            savedItems={editing?.key_items ?? []}
            draftItems={draftKeys}
            onDraftChange={setDraftKeys}
            onSavedProviderUpdated={(updated) => {
              if (updated) {
                setEditing(updated);
                setRows((prev) => prev.map((r) => (r.id === updated.id ? updated : r)));
                useChatProviders.setState((st) => ({
                  providers: st.providers.map((r) => (r.id === updated.id ? updated : r)),
                  loadedAt: Date.now(),
                }));
              } else {
                void load();
              }
            }}
          />
          {endpointChangedOnEdit && (
            <label className="flex flex-col gap-1 rounded-md border border-amber/40 bg-amber/8 p-2 text-[10px] text-amber">
              <span>{tr("已修改 Base URL 或协议类型：出于安全保护，请重新输入 API Key 以确认保存（支持每行一个）")}</span>
              <Input
                type="password"
                autoComplete="new-password"
                value={form.api_key ?? ""}
                onChange={(e) => setForm({ ...form, api_key: e.target.value })}
                placeholder={tr("重新输入 API Key（逗号或换行分隔可填多个）")}
                className="font-mono text-tx"
              />
            </label>
          )}
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              max_tokens
              <Input
                type="number"
                min={0}
                max={65536}
                value={form.max_tokens ?? 0}
                onChange={(event) => {
                  const maxTokens = Number(event.target.value) || 0;
                  manualMaxTokens.current = maxTokens > 0;
                  setForm((current) => ({ ...current, max_tokens: maxTokens }));
                }}
                className="font-mono"
              />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("输入单价 ($/1M)")}
              <Input
                type="text"
                inputMode="decimal"
                value={inPriceDraft}
                onChange={(event) => setInPriceDraft(event.target.value.replace(/[^\d.]/g, ""))}
                placeholder="0"
                className="font-mono"
              />
            </label>
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("输出单价 ($/1M)")}
              <Input
                type="text"
                inputMode="decimal"
                value={outPriceDraft}
                onChange={(event) => setOutPriceDraft(event.target.value.replace(/[^\d.]/g, ""))}
                placeholder="0"
                className="font-mono"
              />
            </label>
          </div>
          {!isJudgeOnlyForm && (() => {
            const effortOptions = form.reasoning_efforts ?? [];
            const hasEffortOptions = effortOptions.length > 0;
            const hasFetchedCatalog = models.length > 0;
            const trimmedModel = form.model.trim();
            const matchedCatalogModel = hasFetchedCatalog
              ? models.find((item) => item.id === trimmedModel)
              : undefined;
            const providerDeclaredSupport = Boolean(matchedCatalogModel?.reasoning_effort_supported);
            const effortHint = !hasFetchedCatalog
              ? tr("思考强度在工作台聊天框按需选择；点击「拉取模型」可同步供应商声明的档位列表。")
              : !matchedCatalogModel
                ? tr("当前模型不在拉取列表中；如需指定思考强度可在工作台聊天框内手动输入。")
                : providerDeclaredSupport
                  ? tr("已拉取模型：供应商声明支持思考强度但未返回档位列表，可在工作台聊天框内手动输入。")
                  : tr("已拉取模型：供应商未返回该模型的思考强度档位；需要时可在工作台聊天框内手动输入。");

            return (
              <div className="flex flex-col gap-1 text-[10px] text-tx3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span>{tr("思考强度档位")}</span>
                  <span className="text-[9.5px] text-tx3">
                    {tr("在工作台聊天框内按需切换")}
                  </span>
                </div>
                {hasEffortOptions ? (
                  <div className="flex flex-wrap items-center gap-1 rounded-md border border-line bg-bg/40 px-2 py-1.5">
                    {effortOptions.map((opt) => (
                      <span
                        key={opt}
                        className="rounded border border-line bg-elev px-1.5 py-0.5 font-mono text-[10px] text-tx2"
                      >
                        {opt}
                      </span>
                    ))}
                  </div>
                ) : (
                  <div className="rounded-md border border-line bg-bg/40 px-2.5 py-1.5 text-[10px] leading-relaxed text-tx3">
                    {effortHint}
                  </div>
                )}
              </div>
            );
          })()}
          <div className="grid gap-2 pt-0.5 sm:grid-cols-2">
            {!isJudgeOnlyForm && (
              <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-bg/50 px-2.5 py-2">
                <div className="min-w-0">
                  <div className="inline-flex items-center gap-1.5 text-[10.5px] font-medium text-tx">
                    <Eye size={12} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
                    {tr("作为视觉辅助模型")}
                  </div>
                  <div className="mt-0.5 truncate text-[9.5px] text-tx3">{tr("验证码或 DOM 无法定位时调用")}</div>
                </div>
                <Switch
                  on={Boolean(form.is_vision)}
                  label={tr("作为视觉辅助模型")}
                  onToggle={() => setForm({ ...form, is_vision: !form.is_vision })}
                />
              </div>
            )}
            {!isJudgeOnlyForm && (
              <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-bg/50 px-2.5 py-2">
                <div className="min-w-0">
                  <div className="inline-flex items-center gap-1.5 text-[10.5px] font-medium text-tx">
                    <Zap size={12} strokeWidth={1.8} className="text-teal" aria-hidden="true" />
                    {tr("作为轻量辅助模型")}
                  </div>
                  <div className="mt-0.5 truncate text-[9.5px] text-tx3">{tr("上下文压缩摘要与自动起标题")}</div>
                </div>
                <Switch
                  on={Boolean(form.is_utility)}
                  label={tr("作为轻量辅助模型")}
                  onToggle={() => setForm({ ...form, is_utility: !form.is_utility })}
                />
              </div>
            )}
            <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-bg/50 px-2.5 py-2">
              <div className="min-w-0">
                <div className="inline-flex items-center gap-1.5 text-[10.5px] font-medium text-tx">
                  <Scale size={12} strokeWidth={1.8} className="text-accent" aria-hidden="true" />
                  {tr("作为判断模型")}
                </div>
                <div className="mt-0.5 truncate text-[9.5px] text-tx3">{tr("验证码路径判断与宫格选块")}</div>
              </div>
              <Switch
                on={Boolean(form.is_judge)}
                label={tr("作为判断模型")}
                onToggle={() => setForm({ ...form, is_judge: !form.is_judge })}
              />
            </div>
          </div>
        </div>
      </Dialog>
      {confirmNode}
    </div>
  );
}

import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Eye, EyeOff, Gauge, Pencil, Plus, RefreshCw, Star, Trash2 } from "lucide-react";
import { Button, EmptyState, IconButton, Input, LabeledSwitch, Panel, Pill, Segment, Select } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { useChatProviders } from "@/stores/chatProviders";
import { toast } from "@/stores/toast";
import {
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

const PROTOCOLS = [
  { value: "openai_chat", label: "OpenAI Chat" },
  { value: "openai_responses", label: "OpenAI Responses" },
  { value: "anthropic_messages", label: "Anthropic" },
  { value: "gemini_native", label: "Gemini" },
];

const EMPTY_FORM: ProviderInput = {
  name: "",
  protocol: "anthropic_messages",
  base_url: "",
  model: "",
  api_key: "",
  max_tokens: 0,
  context_window: 0,
  input_price_per_1m: 0,
  output_price_per_1m: 0,
  is_vision: false,
  is_utility: false,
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

export function ProvidersTab() {
  useLocale();
  const apiKeyFieldId = useId();
  const [rows, setRows] = useState<ProviderRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [form, setForm] = useState<ProviderInput>(EMPTY_FORM);
  const formModelRef = useRef(form.model);
  formModelRef.current = form.model;
  const [editing, setEditing] = useState<ProviderRow | null>(null);
  const [showApiKeys, setShowApiKeys] = useState(false);
  const [saving, setSaving] = useState(false);
  const [models, setModels] = useState<ProviderModel[]>([]);
  const [fetchingModels, setFetchingModels] = useState(false);
  const modelRequest = useRef(0);
  const manualMaxTokens = useRef(false);
  const manualCtxWindow = useRef(false);
  const [testingId, setTestingId] = useState("");
  const [switchingDefault, setSwitchingDefault] = useState(false);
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
  const [ctxWindowDraft, setCtxWindowDraft] = useState("");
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
      useChatProviders.setState({ providers });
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
    manualCtxWindow.current = false;
    setEditing(null);
    setForm(EMPTY_FORM);
    setCtxWindowDraft("");
    setInPriceDraft("");
    setOutPriceDraft("");
    setShowApiKeys(false);
    resetModels();
    setFormOpen(true);
  }

  function openEdit(row: ProviderRow) {
    manualMaxTokens.current = false;
    manualCtxWindow.current = Boolean(row.context_window && row.context_window > 0);
    setEditing(row);
    setForm({
      id: row.id,
      name: row.name,
      protocol: row.protocol,
      base_url: row.base_url,
      model: row.model,
      api_key: "",
      max_tokens: row.max_tokens ?? 0,
      context_window: row.context_window ?? 0,
      input_price_per_1m: row.input_price_per_1m ?? 0,
      output_price_per_1m: row.output_price_per_1m ?? 0,
      is_vision: Boolean(row.is_vision),
      is_utility: Boolean(row.is_utility),
      is_default: Boolean(row.is_default),
      proxy_url: row.proxy_url ?? "",
      extra_headers: row.extra_headers,
    });
    setCtxWindowDraft(row.context_window ? String(row.context_window) : "");
    setInPriceDraft(row.input_price_per_1m ? String(row.input_price_per_1m) : "");
    setOutPriceDraft(row.output_price_per_1m ? String(row.output_price_per_1m) : "");
    setShowApiKeys(false);
    resetModels();
    setFormOpen(true);
  }

  async function submit() {
    if (!form.name.trim() || !form.base_url.trim() || !form.model.trim()) {
      toast(tr("名称、Base URL 与模型为必填"), true);
      return;
    }
    const ctxVal = ctxWindowDraft.trim() === "" ? 0 : Number(ctxWindowDraft);
    const inVal = inPriceDraft.trim() === "" ? 0 : Number(inPriceDraft);
    const outVal = outPriceDraft.trim() === "" ? 0 : Number(outPriceDraft);
    if (!Number.isFinite(ctxVal) || ctxVal < 0 || !Number.isFinite(inVal) || inVal < 0 || !Number.isFinite(outVal) || outVal < 0) {
      toast(tr("上下文窗口与单价必须为非负数字"), true);
      return;
    }
    const parsedKeys = parseApiKeyLines(form.api_key ?? "");
    const existingCount = editing?.key_count ?? (editing?.has_api_key ? 1 : 0);
    if (editing && existingCount > 1 && parsedKeys.length > 0 && parsedKeys.length < existingCount) {
      const ok = await confirm({
        title: tr("确认替换现有 {0} 个 Key？", existingCount),
        text: tr("当前已保存 {0} 个 Key，保存后将被新输入的 {1} 个 Key 完整替换。", existingCount, parsedKeys.length),
        okText: tr("确认替换"),
        tone: "danger",
      });
      if (!ok) return;
    }
    setSaving(true);
    try {
      await saveProvider({
        ...form,
        api_key: parsedKeys[0] ?? "",
        api_keys: parsedKeys,
        context_window: Math.max(0, Math.floor(ctxVal)),
        input_price_per_1m: Math.max(0, inVal),
        output_price_per_1m: Math.max(0, outVal),
      });
      toast(editing ? tr("已保存修改") : tr("已新增供应商"));
      closeForm();
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setSaving(false);
    }
  }

  async function toggleVision(row: ProviderRow, on: boolean) {
    try {
      await saveProvider({
        id: row.id,
        name: row.name,
        protocol: row.protocol,
        base_url: row.base_url,
        model: row.model,
        is_vision: on,
        is_utility: Boolean(row.is_utility),
        max_tokens: row.max_tokens ?? 0,
        context_window: row.context_window ?? 0,
        input_price_per_1m: row.input_price_per_1m ?? 0,
        output_price_per_1m: row.output_price_per_1m ?? 0,
        proxy_url: row.proxy_url ?? "",
        extra_headers: row.extra_headers,
      });
      setRows((prev) => prev.map((r) => (r.id === row.id ? { ...r, is_vision: on } : r)));
      toast(on ? tr("{0} 已设为视觉辅助模型", row.name) : tr("{0} 已取消视觉辅助", row.name));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    }
  }

  async function toggleUtility(row: ProviderRow, on: boolean) {
    try {
      await saveProvider({
        id: row.id,
        name: row.name,
        protocol: row.protocol,
        base_url: row.base_url,
        model: row.model,
        is_vision: Boolean(row.is_vision),
        is_utility: on,
        max_tokens: row.max_tokens ?? 0,
        context_window: row.context_window ?? 0,
        input_price_per_1m: row.input_price_per_1m ?? 0,
        output_price_per_1m: row.output_price_per_1m ?? 0,
        proxy_url: row.proxy_url ?? "",
        extra_headers: row.extra_headers,
      });
      await load();
      toast(on ? tr("{0} 已设为轻量辅助模型（承接压缩与摘要）", row.name) : tr("{0} 已取消轻量辅助", row.name));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    }
  }

  async function runTest(row: ProviderRow) {
    setTestingId(row.id);
    try {
      const res = await testProvider(row.id);
      const latency = res.latency_ms ? ` · ${Math.round(res.latency_ms)}ms` : "";
      const backfilled =
        !(row.context_window && row.context_window > 0) && res.provider?.context_window && res.provider.context_window > 0
          ? ` · ${tr("已自动同步窗口 {0}", fmtWindowShort(res.provider.context_window))}`
          : "";
      toast(tr("{0} 连通正常{1}", row.name, `${latency}${backfilled}`));
      void load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("连通性测试失败"), true);
      void load();
    } finally {
      setTestingId("");
    }
  }

  async function makeDefault(row: ProviderRow) {
    setSwitchingDefault(true);
    try {
      await setDefaultProvider(row.id);
      useChatProviders.getState().select("");
      await load();
      toast(tr("已将 {0} 设为默认模型", row.name));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("设置失败"), true);
    } finally {
      setSwitchingDefault(false);
    }
  }

  function changeModel(model: string) {
    if (form.model.trim() === model.trim()) {
      setForm({ ...form, model });
      return;
    }
    manualMaxTokens.current = false;
    manualCtxWindow.current = false;
    const found = models.find((item) => item.id === model.trim());
    const limit = found?.max_output_tokens;
    const ctxWin = found?.context_window;
    if (ctxWin && ctxWin > 0) {
      setCtxWindowDraft(String(ctxWin));
    } else {
      setCtxWindowDraft("");
    }
    setForm({ ...form, model, max_tokens: limit ?? 0, context_window: ctxWin ?? 0 });
  }

  async function doFetchModels() {
    if (!form.base_url.trim()) return;
    const request = ++modelRequest.current;
    setFetchingModels(true);
    const parsedKeys = parseApiKeyLines(form.api_key ?? "");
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
      const matched = catalog.find((model) => model.id === formModelRef.current.trim());
      if (matched) {
        if (!manualMaxTokens.current && matched.max_output_tokens) {
          setForm((current) => ({ ...current, max_tokens: matched.max_output_tokens! }));
        }
        if (!manualCtxWindow.current && matched.context_window && matched.context_window > 0) {
          setCtxWindowDraft(String(matched.context_window));
          setForm((current) => ({ ...current, context_window: matched.context_window! }));
        }
      }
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
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  return (
    <div className="flex flex-col gap-2.5">
      <Panel
        title={tr("供应商")}
        extra={
          <span className="flex items-center gap-1.5">
            <Button size="sm" onClick={() => void load()} disabled={loading}>
              <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
              {tr("刷新")}
            </Button>
            <Button size="sm" variant="primary" onClick={openCreate}>
              <Plus size={12} strokeWidth={1.7} />
              {tr("新增供应商")}
            </Button>
          </span>
        }
        bodyClassName="overflow-x-auto p-0"
      >
        {error && (
          <p role="alert" className="border-b border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}
        <p className="sticky left-0 px-2.5 py-1 text-[10px] text-tx3 min-[720px]:hidden">{tr("左右滑动查看模型和操作")}</p>
        <table className="w-full min-w-[800px] table-fixed border-collapse text-left">
          <thead>
            <tr>
              {[
                [tr("名称"), "22%"],
                [tr("协议"), "15%"],
                [tr("模型"), "21%"],
                [tr("视觉辅助"), "12%"],
                [tr("状态"), "12%"],
                ["", "18%"],
              ].map(([label, w]) => (
                <th
                  key={label}
                  style={{ width: w }}
                  className="h-8 border-b border-line bg-accent/5 px-2.5 text-[9.5px] font-semibold tracking-wide text-tx3"
                >
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.id} className="border-b border-line last:border-0 hover:bg-accent/6">
                <td className="px-2.5 py-2">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate text-[11.5px] text-tx" title={row.name}>
                      {row.name}
                    </span>
                    {row.is_default && <Pill tone="accent">{tr("默认")}</Pill>}
                  </div>
                  <div className="truncate font-mono text-[9.5px] text-tx3" title={row.base_url}>
                    {row.base_url}
                  </div>
                </td>
                <td className="px-2.5 py-2">
                  <Pill tone="idle">{protocolLabel(row.protocol)}</Pill>
                </td>
                <td className="px-2.5 py-2 font-mono text-[10px] text-tx2" title={row.model}>
                  <div className="truncate">{row.model}</div>
                  {(() => {
                    const effWin = row.context_window && row.context_window > 0 ? row.context_window : row.resolved_context_window;
                    if (!effWin) return null;
                    const isExplicit = Boolean(row.context_window && row.context_window > 0);
                    const suffix = isExplicit ? "" : row.context_window_estimated ? ` (${tr("估算")})` : ` (${tr("自动")})`;
                    return (
                      <div className="mt-0.5 text-[9.5px] text-tx3">
                        {tr("窗口")} {fmtWindowShort(effWin)}{suffix}
                      </div>
                    );
                  })()}
                </td>
                <td className="px-2.5 py-2">
                  <div className="flex flex-col gap-1">
                    <LabeledSwitch
                      on={Boolean(row.is_vision)}
                      label={tr("{0} 视觉辅助", row.name)}
                      onText={tr("视觉辅助")}
                      offText={tr("无视觉")}
                      onToggle={() => void toggleVision(row, !row.is_vision)}
                    />
                    <LabeledSwitch
                      on={Boolean(row.is_utility)}
                      label={tr("{0} 轻量辅助", row.name)}
                      onText={tr("轻量辅助")}
                      offText={tr("无辅助")}
                      onToggle={() => void toggleUtility(row, !row.is_utility)}
                    />
                  </div>
                </td>
                <td className="px-2.5 py-2">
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
                      <span title={tip || undefined}>
                        <Pill tone={tone}>{label}</Pill>
                      </span>
                    );
                  })() : (
                    <Pill tone={row.has_api_key ? "ok" : "warn"}>{row.has_api_key ? tr("已配置密钥") : tr("缺少密钥")}</Pill>
                  )}
                </td>
                <td className="px-2.5 py-2">
                  <div className="flex justify-end gap-0.5">
                    <IconButton
                      label={row.is_default ? tr("{0} 是默认模型", row.name) : tr("将 {0} 设为默认模型", row.name)}
                      aria-pressed={Boolean(row.is_default)}
                      disabled={switchingDefault || Boolean(row.is_default)}
                      onClick={() => void makeDefault(row)}
                      className={row.is_default ? "text-accent" : undefined}
                    >
                      <Star size={13} strokeWidth={1.7} fill={row.is_default ? "currentColor" : "none"} />
                    </IconButton>
                    <IconButton
                      label={tr("测试连通性 {0}", row.name)}
                      title={tr("测试连通性 {0}", row.name)}
                      onClick={() => void runTest(row)}
                      disabled={testingId === row.id}
                    >
                      <Gauge
                        size={14}
                        strokeWidth={1.7}
                        className={testingId === row.id ? "animate-pulse" : undefined}
                      />
                    </IconButton>
                    <IconButton label={tr("编辑 {0}", row.name)} onClick={() => openEdit(row)}>
                      <Pencil size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton
                      label={tr("删除 {0}", row.name)}
                      onClick={() => void doRemove(row)}
                      className="hover:bg-danger/12 hover:text-danger"
                    >
                      <Trash2 size={13} strokeWidth={1.7} />
                    </IconButton>
                  </div>
                </td>
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={6}>
                  {loading ? (
                    <div className="py-8 text-center text-[11px] text-tx3">{tr("正在读取供应商…")}</div>
                  ) : (
                    <EmptyState title={tr("还没有配置模型供应商")} desc={tr("添加一个 OpenAI 兼容或 Anthropic 端点后即可开始对话。")}>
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
        <div className="border-t border-line px-2.5 py-2 text-[9.5px] text-tx3">
          {tr("请求不携带 temperature；max_tokens 由每个供应商单独配置。视觉辅助模型仅在验证码或 DOM 无法定位时调用。")}
        </div>
      </Panel>

      <Panel
        title="YesCaptcha"
        extra={
          <span className="flex items-center gap-1.5">
            {ycLoadError ? (
              <Button size="sm" onClick={() => void loadYesCaptcha()} disabled={ycLoading}>
                {tr("重新加载")}
              </Button>
            ) : (
              <>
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
        <div className="flex flex-col gap-2 px-2.5 py-2.5">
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
          <div className="flex flex-wrap items-center gap-2">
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
            {ycReady && (ycSettings.has_yescaptcha_key || ycUnreadable || ycMismatch) && (
              <Button size="sm" onClick={() => void saveYesCaptcha(true)} disabled={ycSaving}>
                <Trash2 size={12} strokeWidth={1.7} />
                {tr("清除密钥")}
              </Button>
            )}
            {ycReady && ycMismatch && ycSettings.yescaptcha_key_bound_base && (
              <span className="text-[10px] text-tx3">
                {tr("原密钥绑定于 {0}，请恢复原地址、重新填写密钥或清除", ycSettings.yescaptcha_key_bound_base)}
              </span>
            )}
          </div>
        </div>
      </Panel>

      <Panel
        title={tr("单任务预算保护")}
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
        <div className="flex flex-col gap-2 px-2.5 py-2.5">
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

      <Dialog
        open={formOpen}
        onClose={closeForm}
        title={editing ? tr("编辑 {0}", editing.name) : tr("新增供应商")}
        description={tr("密钥只保存在本机密文中；编辑时留空表示不修改。")}
        width={480}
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
        <div className="mt-3 flex flex-col gap-2">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("显示名称")}
            <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="anthropic" />
          </label>
          <div className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("协议")}
            <Segment
              value={form.protocol}
              onChange={(protocol) => {
                if (protocol === form.protocol) return;
                resetModels();
                setForm({ ...form, protocol });
              }}
              options={PROTOCOLS}
              className="flex-wrap"
            />
          </div>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            Base URL
            <Input
              value={form.base_url}
              onChange={(event) => {
                resetModels();
                setForm({ ...form, base_url: event.target.value });
              }}
              className="font-mono"
            />
          </label>
          <div className="flex items-end gap-2">
            <label className="flex min-w-0 flex-1 flex-col gap-1 text-[10px] text-tx3">
              {tr("模型")}
              <Input
                value={form.model}
                onChange={(event) => changeModel(event.target.value)}
                placeholder={tr("输入模型 ID")}
                className="font-mono"
                autoComplete="off"
              />
            </label>
            <Button size="sm" className="shrink-0" onClick={() => void doFetchModels()} disabled={fetchingModels || !form.base_url.trim()}>
              {fetchingModels ? tr("拉取中…") : tr("拉取模型")}
            </Button>
          </div>
          {!!models.length && (
            <div className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              <span>{tr("从拉取结果选择模型")}</span>
              <Select
                value={models.some((model) => model.id === form.model) ? form.model : ""}
                onChange={(nextModel) => changeModel(nextModel)}
                options={models.map((model) => {
                  const baseLbl = model.label || model.id;
                  const winLbl = model.context_window ? ` · ${fmtWindowShort(model.context_window)} ctx` : "";
                  return { value: model.id, label: `${baseLbl}${winLbl}` };
                })}
                placeholder={tr("选择模型")}
                ariaLabel={tr("从拉取结果选择模型")}
                searchable
                mono
              />
            </div>
          )}
          {(() => {
            const draftKeys = parseApiKeyLines(form.api_key ?? "");
            const existingCount = editing?.key_count ?? (editing?.has_api_key ? 1 : 0);
            const maskedList = editing?.masked_api_keys ?? (editing?.masked_api_key ? [editing.masked_api_key] : []);
            return (
              <div className="flex flex-col gap-1">
                <div className="flex items-center justify-between gap-2 text-[10px] text-tx3">
                  <label htmlFor={apiKeyFieldId} className="cursor-pointer">
                    API Key{" "}
                    {editing && <span className="text-tx3">{tr("（留空表示不修改）")}</span>}
                  </label>
                  <div className="flex items-center gap-2">
                    {draftKeys.length > 1 ? (
                      <span className="font-mono text-accent">{tr("将写入 {0} 个 Key 轮询", draftKeys.length)}</span>
                    ) : draftKeys.length === 1 ? (
                      <span className="font-mono text-tx2">{tr("将写入 1 个 Key")}</span>
                    ) : existingCount > 1 ? (
                      <span className="font-mono text-teal">{tr("当前已保存 {0} 个 Key", existingCount)}</span>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setShowApiKeys((v) => !v)}
                      aria-label={showApiKeys ? tr("隐藏密钥") : tr("显示密钥")}
                      className="inline-flex items-center gap-1 rounded border border-line bg-panel2 px-1.5 py-0.5 text-[9.5px] text-tx3 hover:text-tx"
                    >
                      {showApiKeys ? <EyeOff size={10} /> : <Eye size={10} />}
                      {showApiKeys ? tr("隐藏") : tr("显示")}
                    </button>
                  </div>
                </div>
                <textarea
                  id={apiKeyFieldId}
                  aria-label="API Key"
                  rows={3}
                  spellCheck={false}
                  autoComplete="off"
                  value={form.api_key ?? ""}
                  onChange={(event) => {
                    resetModels();
                    setForm({ ...form, api_key: event.target.value });
                  }}
                  style={
                    !showApiKeys && (form.api_key ?? "").length > 0
                      ? ({ WebkitTextSecurity: "disc" } as React.CSSProperties)
                      : undefined
                  }
                  placeholder={
                    editing?.has_api_key
                      ? tr("留空保持现有密钥；填写新密钥将替换原池（每行一个，支持多 Key 轮询）")
                      : tr("每行一个 API Key（或逗号分隔），填写多个时自动轮询并在 401/402/403/429 时故障切换")
                  }
                  className="min-h-[68px] w-full resize-y rounded-md border border-line-strong bg-bg px-2.5 py-1.5 font-mono text-[11px] leading-relaxed text-tx outline-none placeholder:font-sans placeholder:text-tx3/80 focus:border-accent/50"
                />
                {editing && maskedList.length > 0 && draftKeys.length === 0 && (
                  <div className="flex flex-wrap items-center gap-1 pt-0.5">
                    {maskedList.slice(0, 6).map((masked, idx) => (
                      <span
                        key={`${masked}-${idx}`}
                        className="rounded border border-line bg-panel2 px-1.5 py-0.5 font-mono text-[9.5px] text-tx3"
                      >
                        {masked}
                      </span>
                    ))}
                    {existingCount > 6 && (
                      <span className="font-mono text-[9.5px] text-tx3">
                        +{existingCount - 6}
                      </span>
                    )}
                  </div>
                )}
              </div>
            );
          })()}
          <div className="grid grid-cols-3 gap-2">
            <label className="flex min-w-0 flex-col gap-1 text-[10px] text-tx3">
              {tr("上下文窗口")}
              <Input
                type="text"
                inputMode="numeric"
                value={ctxWindowDraft}
                onChange={(event) => {
                  const cleaned = event.target.value.replace(/[^\d]/g, "");
                  manualCtxWindow.current = cleaned !== "";
                  setCtxWindowDraft(cleaned);
                }}
                placeholder="0 = auto"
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
          <div className="flex items-end gap-2">
            <label className="flex w-[130px] flex-col gap-1 text-[10px] text-tx3">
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
              />
            </label>
            <div className="flex flex-1 flex-wrap items-center gap-3 pb-1.5 text-[10.5px] text-tx2">
              <span className="inline-flex items-center gap-1.5">
                <LabeledSwitch
                  on={Boolean(form.is_vision)}
                  label={tr("作为视觉辅助模型")}
                  onText={tr("已启用")}
                  offText={tr("未启用")}
                  onToggle={() => setForm({ ...form, is_vision: !form.is_vision })}
                />
                {tr("作为视觉辅助模型")}
              </span>
              <span className="inline-flex items-center gap-1.5">
                <LabeledSwitch
                  on={Boolean(form.is_utility)}
                  label={tr("作为轻量辅助模型")}
                  onText={tr("已启用")}
                  offText={tr("未启用")}
                  onToggle={() => setForm({ ...form, is_utility: !form.is_utility })}
                />
                {tr("作为轻量辅助模型")}
              </span>
            </div>
          </div>
        </div>
      </Dialog>
      {confirmNode}
    </div>
  );
}

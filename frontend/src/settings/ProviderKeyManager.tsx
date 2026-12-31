import { tr } from "@/i18n";
import { useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronUp,
  Clock,
  Eye,
  EyeOff,
  Gauge,
  Pencil,
  Plus,
  RotateCcw,
  Star,
  Trash2,
} from "lucide-react";
import { Button, Input, Textarea } from "@/components/ui/primitives";
import { toast } from "@/stores/toast";
import {
  addProviderKeys,
  deleteProviderKey,
  resetProviderKeyCooldown,
  testProviderKey,
  updateProviderKey,
  type ProviderKeyItem,
  type ProviderRow,
} from "./settingsApi";

export interface DraftKeyItem {
  tempId: string;
  api_key: string;
  masked: string;
  note: string;
  enabled: boolean;
  is_primary: boolean;
  allowed_models: string[];
  max_concurrency: number;
  balance_note: string;
  spend_limit: number;
}

function maskKeyClient(raw: string): string {
  const s = raw.trim();
  if (!s) return "";
  if (s.length <= 8) return `${s.slice(0, 2)}...${s.slice(-2)}`;
  return `${s.slice(0, 4)}...${s.slice(-4)}`;
}

function parseLines(raw: string): string[] {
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

const DEFAULT_VISIBLE_COUNT = 5;

export function ProviderKeyManager({
  providerId,
  availableModels,
  savedItems,
  draftItems,
  onSavedProviderUpdated,
  onDraftChange,
}: {
  providerId?: string;
  availableModels: string[];
  savedItems: ProviderKeyItem[];
  draftItems: DraftKeyItem[];
  onSavedProviderUpdated: (provider?: ProviderRow) => void;
  onDraftChange: (items: DraftKeyItem[]) => void;
}) {
  const isSavedMode = Boolean(providerId);
  const [expanded, setExpanded] = useState(false);
  const [adding, setAdding] = useState(!isSavedMode && draftItems.length === 0);
  const [addRaw, setAddRaw] = useState("");
  const [addNote, setAddNote] = useState("");
  const [addShowRaw, setAddShowRaw] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [testingId, setTestingId] = useState("");
  const [editingNoteId, setEditingNoteId] = useState("");
  const [noteDraft, setNoteDraft] = useState("");
  const [detailEditId, setDetailEditId] = useState("");
  const [detailKeyVal, setDetailKeyVal] = useState("");
  const [detailShowKey, setDetailShowKey] = useState(false);
  const [detailConc, setDetailConc] = useState("0");
  const [detailBalance, setDetailBalance] = useState("");
  const [detailSpend, setDetailSpend] = useState("0");
  const [detailModels, setDetailModels] = useState<string[]>([]);

  const items: Array<
    ProviderKeyItem & { _draft?: DraftKeyItem }
  > = isSavedMode
    ? savedItems
    : draftItems.map((d, idx) => ({
        id: d.tempId,
        index: idx,
        masked: d.masked,
        note: d.note,
        enabled: d.enabled,
        is_primary: d.is_primary,
        allowed_models: d.allowed_models,
        max_concurrency: d.max_concurrency,
        balance_note: d.balance_note,
        spend_limit: d.spend_limit,
        cooling_sec: 0,
        is_hard_failed: false,
        last_error: "",
        success_count: 0,
        fail_count: 0,
        in_flight: 0,
        _draft: d,
      }));

  const enabledCount = items.filter((i) => i.enabled).length;
  const visibleItems = expanded ? items : items.slice(0, DEFAULT_VISIBLE_COUNT);

  function openDetail(item: ProviderKeyItem) {
    if (detailEditId === item.id) {
      setDetailEditId("");
      return;
    }
    setDetailEditId(item.id);
    setDetailKeyVal("");
    setDetailShowKey(false);
    setDetailConc(String(item.max_concurrency || 0));
    setDetailBalance(item.balance_note || "");
    setDetailSpend(String(item.spend_limit || 0));
    setDetailModels(item.allowed_models ? [...item.allowed_models] : []);
  }

  async function handleAddKeys() {
    const parsed = parseLines(addRaw);
    if (!parsed.length) {
      toast(tr("请输入至少一个 API Key"), true);
      return;
    }
    if (isSavedMode && providerId) {
      setBusyId("__add__");
      try {
        const res = await addProviderKeys(providerId, {
          keys: parsed.map((k) => ({
            api_key: k,
            note: parsed.length === 1 ? addNote.trim() : addNote.trim(),
            enabled: true,
          })),
        });
        setAddRaw("");
        setAddNote("");
        setAdding(false);
        onSavedProviderUpdated(res.provider);
        toast(
          res.skipped > 0
            ? tr("已新增 {0} 个密钥（跳过 {1} 个重复）", res.added, res.skipped)
            : tr("已新增 {0} 个密钥", res.added)
        );
      } catch (err) {
        toast(err instanceof Error ? err.message : tr("添加密钥失败"), true);
      } finally {
        setBusyId("");
      }
      return;
    }
    const existingSet = new Set(draftItems.map((d) => d.api_key));
    const next = [...draftItems];
    let added = 0;
    for (const k of parsed) {
      if (existingSet.has(k)) continue;
      existingSet.add(k);
      next.push({
        tempId: `draft_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        api_key: k,
        masked: maskKeyClient(k),
        note: addNote.trim(),
        enabled: true,
        is_primary: next.length === 0,
        allowed_models: [],
        max_concurrency: 0,
        balance_note: "",
        spend_limit: 0,
      });
      added += 1;
    }
    onDraftChange(next);
    setAddRaw("");
    setAddNote("");
    if (added > 0) setAdding(false);
    toast(tr("已加入 {0} 个密钥（保存供应商后生效）", added));
  }

  async function patchKey(
    item: ProviderKeyItem,
    patch: {
      api_key?: string;
      note?: string;
      enabled?: boolean;
      is_primary?: boolean;
      allowed_models?: string[];
      max_concurrency?: number;
      balance_note?: string;
      spend_limit?: number;
    }
  ) {
    if (isSavedMode && providerId) {
      setBusyId(item.id);
      try {
        const res = await updateProviderKey(providerId, item.id, patch);
        onSavedProviderUpdated(res.provider);
      } catch (err) {
        toast(err instanceof Error ? err.message : tr("更新密钥失败"), true);
      } finally {
        setBusyId("");
      }
      return;
    }
    const next = draftItems.map((d) => {
      if (d.tempId !== item.id) {
        return patch.is_primary ? { ...d, is_primary: false } : d;
      }
      const nextKey = patch.api_key?.trim() ? patch.api_key.trim() : d.api_key;
      return {
        ...d,
        api_key: nextKey,
        masked: maskKeyClient(nextKey),
        note: patch.note !== undefined ? patch.note : d.note,
        enabled: patch.enabled !== undefined ? patch.enabled : d.enabled,
        is_primary: patch.is_primary !== undefined ? patch.is_primary : d.is_primary,
        allowed_models: patch.allowed_models !== undefined ? patch.allowed_models : d.allowed_models,
        max_concurrency: patch.max_concurrency !== undefined ? patch.max_concurrency : d.max_concurrency,
        balance_note: patch.balance_note !== undefined ? patch.balance_note : d.balance_note,
        spend_limit: patch.spend_limit !== undefined ? patch.spend_limit : d.spend_limit,
      };
    });
    onDraftChange(next);
  }

  async function removeKey(item: ProviderKeyItem) {
    if (isSavedMode && providerId) {
      setBusyId(item.id);
      try {
        const res = await deleteProviderKey(providerId, item.id);
        if (detailEditId === item.id) setDetailEditId("");
        onSavedProviderUpdated(res.provider);
        toast(tr("已移除密钥"));
      } catch (err) {
        toast(err instanceof Error ? err.message : tr("移除失败"), true);
      } finally {
        setBusyId("");
      }
      return;
    }
    onDraftChange(draftItems.filter((d) => d.tempId !== item.id));
    if (detailEditId === item.id) setDetailEditId("");
  }

  async function runSingleTest(item: ProviderKeyItem) {
    if (!isSavedMode || !providerId) return;
    setTestingId(item.id);
    try {
      const res = await testProviderKey(providerId, item.id);
      onSavedProviderUpdated(res.provider);
      const ms = res.latency_ms ? ` · ${Math.round(res.latency_ms)}ms` : "";
      toast(tr("密钥 {0} 连通正常{1}", item.masked, ms));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("连通性测试失败"), true);
    } finally {
      setTestingId("");
    }
  }

  async function resetCooldown(item: ProviderKeyItem) {
    if (!isSavedMode || !providerId) return;
    setBusyId(item.id);
    try {
      const res = await resetProviderKeyCooldown(providerId, item.id);
      onSavedProviderUpdated(res.provider);
      toast(tr("已重置密钥冷却状态"));
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("重置失败"), true);
    } finally {
      setBusyId("");
    }
  }

  async function saveDetail(item: ProviderKeyItem) {
    const conc = Math.max(0, Math.min(1000, Number(detailConc) || 0));
    const spend = Math.max(0, Number(detailSpend) || 0);
    await patchKey(item, {
      ...(detailKeyVal.trim() ? { api_key: detailKeyVal.trim() } : {}),
      max_concurrency: conc,
      balance_note: detailBalance.trim(),
      spend_limit: spend,
      allowed_models: detailModels,
    });
    setDetailEditId("");
    toast(tr("已更新密钥配置"));
  }

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-center justify-between gap-2 text-[10px] text-tx3">
        <span className="font-medium text-tx">
          {tr("账号密钥池")}
          {items.length > 0 && (
            <span className="ml-1.5 font-mono text-[9.5px] text-tx3">
              ({tr("{0}/{1} 个在用", enabledCount, items.length)})
            </span>
          )}
        </span>
        <span className="text-[9.5px] text-tx3">
          {tr("支持单条启停、首选置顶、按模型限定与故障自动切换")}
        </span>
      </div>

      <div className="overflow-hidden rounded-lg border border-line bg-bg/35">
        {visibleItems.map((item) => {
          const isBusy = busyId === item.id;
          const isTesting = testingId === item.id;
          const isCooling = item.cooling_sec > 0;
          const isEditingDetail = detailEditId === item.id;
          const isEditingNote = editingNoteId === item.id;
          const scopeLabel =
            item.allowed_models.length > 0
              ? tr("限定 {0} 个模型", item.allowed_models.length)
              : tr("全部模型");
          const concLabel =
            item.max_concurrency > 0
              ? tr("并发 {0}", item.max_concurrency)
              : tr("并发不限");
          const balLabel = item.balance_note ? item.balance_note : tr("设置余额");
          const spendLabel =
            item.spend_limit > 0
              ? tr("上限 ${0}", item.spend_limit)
              : tr("无消费上限");

          return (
            <div
              key={item.id}
              className={`border-b border-line last:border-b-0 px-2.5 py-2 transition-colors ${
                item.enabled ? "" : "opacity-60"
              }`}
            >
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => void patchKey(item, { enabled: !item.enabled })}
                  title={item.enabled ? tr("点击停用") : tr("点击启用")}
                  aria-label={item.enabled ? tr("停用密钥") : tr("启用密钥")}
                  className={`inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full border transition-colors ${
                    !item.enabled
                      ? "border-line-strong bg-transparent text-transparent"
                      : isCooling
                        ? "border-amber bg-amber/20 text-amber"
                        : "border-accent bg-accent text-[color:var(--accent-fg)]"
                  }`}
                >
                  {isCooling ? <Clock size={10} strokeWidth={2.2} /> : <Check size={10} strokeWidth={2.6} />}
                </button>

                <span className="font-mono text-[11px] font-medium text-tx">{item.masked}</span>

                {isEditingNote ? (
                  <Input
                    autoFocus
                    value={noteDraft}
                    onChange={(e) => setNoteDraft(e.target.value)}
                    onBlur={() => {
                      setEditingNoteId("");
                      if (noteDraft.trim() !== item.note) {
                        void patchKey(item, { note: noteDraft.trim() });
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        setEditingNoteId("");
                        if (noteDraft.trim() !== item.note) {
                          void patchKey(item, { note: noteDraft.trim() });
                        }
                      } else if (e.key === "Escape") {
                        setEditingNoteId("");
                      }
                    }}
                    placeholder={tr("输入备注")}
                    className="h-5 w-28 px-1.5 text-[10px]"
                  />
                ) : (
                  <button
                    type="button"
                    onClick={() => {
                      setEditingNoteId(item.id);
                      setNoteDraft(item.note || "");
                    }}
                    className="rounded border border-line bg-panel2/80 px-1.5 py-0.5 text-[9.5px] text-tx2 hover:border-accent/40 hover:text-tx"
                  >
                    {item.note || tr("加备注")}
                  </button>
                )}

                <button
                  type="button"
                  onClick={() => openDetail(item)}
                  title={tr("编辑单条密钥配置")}
                  aria-label={tr("编辑单条密钥配置")}
                  className={`rounded p-1 text-tx3 hover:bg-accent/10 hover:text-tx ${isEditingDetail ? "bg-accent/12 text-accent" : ""}`}
                >
                  <Pencil size={11} strokeWidth={1.7} />
                </button>

                <button
                  type="button"
                  onClick={() => openDetail(item)}
                  className={`rounded border px-1.5 py-0.5 text-[9.5px] ${
                    item.allowed_models.length > 0
                      ? "border-accent/40 bg-accent/10 text-accent"
                      : "border-line bg-panel2/70 text-tx2 hover:text-tx"
                  }`}
                >
                  {scopeLabel}
                </button>

                <button
                  type="button"
                  onClick={() => openDetail(item)}
                  className="text-[9.5px] text-tx3 hover:text-tx"
                >
                  {concLabel}
                </button>
                <button
                  type="button"
                  onClick={() => openDetail(item)}
                  className="text-[9.5px] text-tx3 hover:text-tx"
                >
                  {balLabel}
                </button>
                <button
                  type="button"
                  onClick={() => openDetail(item)}
                  className="text-[9.5px] text-tx3 hover:text-tx"
                >
                  {spendLabel}
                </button>

                {isCooling && (
                  <span
                    className="inline-flex items-center gap-1 rounded bg-amber/15 px-1.5 py-0.5 font-mono text-[9.5px] text-amber"
                    title={item.last_error || undefined}
                  >
                    {tr("冷却 {0}s", item.cooling_sec)}
                    {isSavedMode && (
                      <button
                        type="button"
                        onClick={() => void resetCooldown(item)}
                        title={tr("重置冷却")}
                        className="hover:text-tx"
                      >
                        <RotateCcw size={9} />
                      </button>
                    )}
                  </span>
                )}
              </div>

              <div className="mt-1.5 flex flex-wrap items-center justify-end gap-2 text-[10px]">
                {item.last_error && !isCooling && (
                  <span className="mr-auto max-w-[240px] truncate text-[9.5px] text-danger" title={item.last_error}>
                    {item.last_error}
                  </span>
                )}
                {isSavedMode && (
                  <button
                    type="button"
                    disabled={isTesting || isBusy}
                    onClick={() => void runSingleTest(item)}
                    className="inline-flex items-center gap-0.5 text-tx3 hover:text-accent disabled:opacity-50"
                  >
                    <Gauge size={10} className={isTesting ? "animate-pulse" : undefined} />
                    {isTesting ? tr("测试中…") : tr("测连通")}
                  </button>
                )}
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => void patchKey(item, { enabled: !item.enabled })}
                  className="text-tx3 hover:text-tx disabled:opacity-50"
                >
                  {item.enabled ? tr("停用") : tr("启用")}
                </button>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => void removeKey(item)}
                  className="inline-flex items-center gap-0.5 text-tx3 hover:text-danger disabled:opacity-50"
                >
                  <Trash2 size={10} />
                  {tr("移除")}
                </button>
                {item.is_primary ? (
                  <span className="inline-flex items-center gap-0.5 rounded-full border border-accent/45 bg-accent/14 px-2 py-0.5 text-[9.5px] font-medium text-accent">
                    <Star size={9} fill="currentColor" />
                    {tr("首选")}
                  </span>
                ) : (
                  <button
                    type="button"
                    disabled={isBusy}
                    onClick={() => void patchKey(item, { is_primary: true })}
                    className="text-tx3 hover:text-accent disabled:opacity-50"
                  >
                    {tr("设为首选")}
                  </button>
                )}
              </div>

              {isEditingDetail && (
                <div className="mt-2 flex flex-col gap-2 rounded-md border border-line bg-panel2/60 p-2.5">
                  <div className="grid gap-2 sm:grid-cols-3">
                    <label className="flex flex-col gap-1 text-[9.5px] text-tx3">
                      {tr("并发上限（0=不限）")}
                      <Input
                        type="text"
                        inputMode="numeric"
                        value={detailConc}
                        onChange={(e) => setDetailConc(e.target.value.replace(/[^\d]/g, ""))}
                        className="h-7 font-mono text-[10.5px]"
                      />
                    </label>
                    <label className="flex flex-col gap-1 text-[9.5px] text-tx3">
                      {tr("余额备注")}
                      <Input
                        value={detailBalance}
                        onChange={(e) => setDetailBalance(e.target.value)}
                        placeholder={tr("例如 $20 / 免费额度")}
                        className="h-7 text-[10.5px]"
                      />
                    </label>
                    <label className="flex flex-col gap-1 text-[9.5px] text-tx3">
                      {tr("消费上限 USD（0=不限）")}
                      <Input
                        type="text"
                        inputMode="decimal"
                        value={detailSpend}
                        onChange={(e) => setDetailSpend(e.target.value.replace(/[^\d.]/g, ""))}
                        className="h-7 font-mono text-[10.5px]"
                      />
                    </label>
                  </div>

                  {availableModels.length > 0 && (
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center justify-between text-[9.5px] text-tx3">
                        <span>{tr("适用模型（留空表示全部模型）")}</span>
                        {detailModels.length > 0 && (
                          <button
                            type="button"
                            onClick={() => setDetailModels([])}
                            className="text-accent hover:underline"
                          >
                            {tr("恢复全部模型")}
                          </button>
                        )}
                      </div>
                      <div className="flex flex-wrap gap-1">
                        {availableModels.map((mid) => {
                          const active = detailModels.includes(mid);
                          return (
                            <button
                              key={mid}
                              type="button"
                              onClick={() =>
                                setDetailModels((prev) =>
                                  prev.includes(mid) ? prev.filter((x) => x !== mid) : [...prev, mid]
                                )
                              }
                              className={`rounded-full border px-2 py-0.5 font-mono text-[9.5px] ${
                                active
                                  ? "border-accent/55 bg-accent/14 text-accent"
                                  : "border-line bg-bg/60 text-tx3 hover:text-tx"
                              }`}
                            >
                              {mid}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  <div className="flex flex-col gap-1">
                    <div className="flex items-center justify-between text-[9.5px] text-tx3">
                      <span>{tr("替换该条 API Key（留空不改）")}</span>
                      <button
                        type="button"
                        onClick={() => setDetailShowKey((v) => !v)}
                        className="inline-flex items-center gap-1 text-tx3 hover:text-tx"
                      >
                        {detailShowKey ? <EyeOff size={10} /> : <Eye size={10} />}
                        {detailShowKey ? tr("隐藏") : tr("显示")}
                      </button>
                    </div>
                    <Input
                      type={detailShowKey ? "text" : "password"}
                      autoComplete="new-password"
                      value={detailKeyVal}
                      onChange={(e) => setDetailKeyVal(e.target.value)}
                      placeholder={tr("输入新的单个 API Key")}
                      className="h-7 font-mono text-[10.5px]"
                    />
                  </div>

                  <div className="flex items-center justify-end gap-1.5">
                    <Button size="sm" onClick={() => setDetailEditId("")}>
                      {tr("取消")}
                    </Button>
                    <Button size="sm" variant="primary" disabled={isBusy} onClick={() => void saveDetail(item)}>
                      {tr("保存密钥配置")}
                    </Button>
                  </div>
                </div>
              )}
            </div>
          );
        })}

        {items.length === 0 && !adding && (
          <div className="px-3 py-3 text-center text-[10.5px] text-tx3">
            {tr("尚未添加 API Key，点击下方添加密钥（支持一次粘贴多行批量导入）。")}
          </div>
        )}

        {items.length > DEFAULT_VISIBLE_COUNT && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="flex w-full items-center gap-2 border-t border-line bg-panel2/40 px-2.5 py-2 text-[10.5px] text-tx2 hover:bg-accent/8 hover:text-tx"
          >
            {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            <span>{tr("全部 {0} 个密钥", items.length)}</span>
            <span className="rounded bg-bg/70 px-1.5 py-0.5 font-mono text-[9.5px] text-tx3">
              {tr("{0} 个在用", enabledCount)}
            </span>
          </button>
        )}

        <div className="border-t border-line bg-panel2/25 px-2.5 py-2">
          {adding ? (
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between text-[9.5px] text-tx3">
                <span>{tr("添加单个或多个 API Key（每行一个，追加到密钥池）")}</span>
                <button
                  type="button"
                  onClick={() => setAddShowRaw((v) => !v)}
                  className="inline-flex items-center gap-1 text-tx3 hover:text-tx"
                >
                  {addShowRaw ? <EyeOff size={10} /> : <Eye size={10} />}
                  {addShowRaw ? tr("隐藏") : tr("显示")}
                </button>
              </div>
              <Textarea
                rows={2}
                spellCheck={false}
                autoComplete="off"
                value={addRaw}
                onChange={(e) => setAddRaw(e.target.value)}
                style={
                  !addShowRaw && addRaw.length > 0
                    ? ({ WebkitTextSecurity: "disc" } as React.CSSProperties)
                    : undefined
                }
                placeholder={tr("每行粘贴一个 API Key，自动去重并追加")}
                className="min-h-[54px] resize-y font-mono text-[10.5px]"
              />
              <div className="flex flex-wrap items-center gap-1.5">
                <Input
                  value={addNote}
                  onChange={(e) => setAddNote(e.target.value)}
                  placeholder={tr("可选备注（如 主号 / 备用）")}
                  className="h-7 min-w-[140px] flex-1 text-[10.5px]"
                />
                <Button size="sm" onClick={() => { setAdding(false); setAddRaw(""); setAddNote(""); }}>
                  {tr("取消")}
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={busyId === "__add__" || !addRaw.trim()}
                  onClick={() => void handleAddKeys()}
                >
                  {busyId === "__add__" ? tr("添加中…") : tr("添加密钥")}
                </Button>
              </div>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setAdding(true)}
              className="inline-flex items-center gap-1.5 text-[10.5px] text-tx2 hover:text-accent"
            >
              <Plus size={12} strokeWidth={1.8} />
              {tr("添加另一个密钥")}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

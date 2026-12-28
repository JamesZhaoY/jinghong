import { tr } from "@/i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import { Lock, RefreshCw, Search, Shield, ShieldAlert, ShieldCheck, X } from "lucide-react";
import { Button, EmptyState, IconButton, Input, Panel, Pill, Select, Switch } from "@/components/ui/primitives";
import { PaginationBar } from "@/components/ui/PaginationBar";
import { useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import {
  loadWatchdogLedger,
  loadWatchdogStatus,
  updateWatchdogConfig,
  type WatchdogConfigState,
  type WatchdogLedgerEvent,
  type WatchdogMode,
  type WatchdogStatusPayload,
} from "./settingsApi";

const PAGE_SIZE = 30;

const MODE_OPTIONS: Array<{
  value: WatchdogMode;
  title: () => string;
  desc: () => string;
  tone: "teal" | "amber" | "accent";
}> = [
  {
    value: "protect",
    title: () => tr("保护模式"),
    desc: () => tr("默认推荐。自动对模型出口敏感信息做占位脱敏并隔离不可信外部内容；高风险动作门禁默认关闭，可按需开启。"),
    tone: "teal",
  },
  {
    value: "strict",
    title: () => tr("严格模式"),
    desc: () => tr("强制脱敏邮箱、手机号与卡号；开启高风险动作门禁后，删除、发送邮件、对外发布及凭据导出等操作需人工确认。"),
    tone: "accent",
  },
  {
    value: "audit",
    title: () => tr("审计模式"),
    desc: () => tr("仅检测并写入脱敏事件账本，不修改模型请求内容，也不拦截或暂停工具执行。"),
    tone: "amber",
  },
];

function fmtTimestamp(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "—";
  const ms = ts > 1e12 ? ts : ts * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function directionLabel(dir: string): string {
  switch (dir) {
    case "outbound":
      return tr("出口");
    case "inbound":
      return tr("入站");
    case "gate":
      return tr("门禁");
    case "config":
      return tr("策略");
    default:
      return dir || "—";
  }
}

function actionLabel(action: string): string {
  switch (action) {
    case "redacted":
      return tr("已脱敏");
    case "isolated":
      return tr("已隔离");
    case "blocked":
      return tr("已阻止");
    case "approval_required":
      return tr("待人工确认");
    case "noticed":
      return tr("风险提示");
    case "flagged":
      return tr("仅记录");
    case "restored_controlled":
      return tr("受控还原");
    case "denied_restore":
    case "denied_restore_policy":
      return tr("拒绝还原");
    case "updated":
      return tr("策略变更");
    case "allowed":
      return tr("放行");
    default:
      return action || "—";
  }
}

function actionTone(action: string): "ok" | "warn" | "err" | "idle" | "accent" {
  switch (action) {
    case "blocked":
    case "denied_restore":
    case "denied_restore_policy":
      return "err";
    case "approval_required":
    case "flagged":
    case "noticed":
      return "warn";
    case "redacted":
    case "isolated":
    case "restored_controlled":
      return "ok";
    case "updated":
      return "accent";
    default:
      return "idle";
  }
}

export function WatchdogTab() {
  const [status, setStatus] = useState<WatchdogStatusPayload | null>(null);
  const [events, setEvents] = useState<WatchdogLedgerEvent[]>([]);
  const [total, setTotal] = useState(0);
  const [loadingStatus, setLoadingStatus] = useState(true);
  const [loadingLedger, setLoadingLedger] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [ledgerError, setLedgerError] = useState("");

  const [direction, setDirection] = useState("");
  const [actionFilter, setActionFilter] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const { confirm, confirmNode } = useConfirm();
  const ledgerAbortRef = useRef<AbortController | null>(null);
  const ledgerSeqRef = useRef(0);

  const refreshStatus = useCallback(async () => {
    setLoadingStatus(true);
    setError("");
    try {
      const data = await loadWatchdogStatus();
      setStatus(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("读取看门狗状态失败"));
    } finally {
      setLoadingStatus(false);
    }
  }, []);

  const refreshLedger = useCallback(async () => {
    ledgerAbortRef.current?.abort();
    const controller = new AbortController();
    ledgerAbortRef.current = controller;
    const seq = ++ledgerSeqRef.current;
    setLoadingLedger(true);
    setLedgerError("");
    try {
      const data = await loadWatchdogLedger({
        direction,
        action: actionFilter,
        q: query,
        limit: PAGE_SIZE,
        offset,
        signal: controller.signal,
      });
      if (seq !== ledgerSeqRef.current) return;
      const nextEvents = Array.isArray(data.events) ? data.events : [];
      const rawTotal = Number(data.total || 0);
      const nextTotal = Number.isFinite(rawTotal) && rawTotal > 0 ? Math.floor(rawTotal) : 0;
      if (offset > 0 && nextEvents.length === 0) {
        const clampedOffset = nextTotal > 0 ? Math.max(0, Math.floor((nextTotal - 1) / PAGE_SIZE) * PAGE_SIZE) : 0;
        if (clampedOffset < offset) {
          setOffset(clampedOffset);
          return;
        }
      }
      setEvents(nextEvents);
      setTotal(nextTotal);
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) return;
      if (seq !== ledgerSeqRef.current) return;
      setLedgerError(err instanceof Error ? err.message : tr("读取看门狗账本失败"));
    } finally {
      if (seq === ledgerSeqRef.current) setLoadingLedger(false);
    }
  }, [direction, actionFilter, query, offset]);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  useEffect(() => {
    void refreshLedger();
    return () => ledgerAbortRef.current?.abort();
  }, [refreshLedger]);

  async function applyPatch(patch: Partial<WatchdogConfigState>) {
    setSaving(true);
    try {
      const next = await updateWatchdogConfig(patch);
      setStatus(next);
      toast(tr("系统看门狗策略已更新"));
      void refreshLedger();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("更新看门狗策略失败"), true);
    } finally {
      setSaving(false);
    }
  }

  async function handleSelectMode(nextMode: WatchdogMode) {
    const curMode = status?.mode;
    if (!curMode || curMode === nextMode || saving) return;
    if (nextMode === "audit") {
      const ok = await confirm({
        title: tr("切换到审计模式？"),
        text: tr("审计模式仅检测并记录事件，不会对模型出口做占位脱敏，也不会隔离外部内容或拦截高风险动作。仅建议在排障期间短暂开启。"),
        okText: tr("切换为审计模式"),
        tone: "danger",
      });
      if (!ok) return;
    }
    await applyPatch({ watchdog_mode: nextMode });
  }

  const cfg = status?.config;
  const sum = status?.summary;
  const mode = status?.mode ?? "protect";

  const ModeIcon = mode === "audit" ? ShieldAlert : mode === "strict" ? ShieldCheck : Shield;
  const modeToneClass =
    mode === "audit"
      ? "border-amber/35 bg-amber/8 text-amber"
      : mode === "strict"
        ? "border-accent/35 bg-accent/10 text-accent"
        : "border-teal/35 bg-teal/8 text-teal";

  return (
    <div className="flex flex-col gap-3">
      {confirmNode}

      <Panel
        title={
          <span className="inline-flex items-center gap-1.5">
            <Shield size={14} strokeWidth={1.7} />
            {tr("系统看门狗")}
          </span>
        }
        extra={
          <div className="flex items-center gap-2">
            <Pill tone={mode === "audit" ? "warn" : mode === "strict" ? "accent" : "ok"}>
              {mode === "audit" ? tr("审计模式") : mode === "strict" ? tr("严格模式") : tr("保护模式")}
            </Pill>
            <IconButton
              label={tr("刷新状态")}
              onClick={() => {
                void refreshStatus();
                void refreshLedger();
              }}
            >
              <RefreshCw size={13} strokeWidth={1.7} className={loadingStatus || loadingLedger ? "animate-spin" : ""} />
            </IconButton>
          </div>
        }
      >
        {error ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/30 bg-danger/8 px-3 py-2 text-[11px] text-danger">
            <span>{error}</span>
            <Button size="sm" onClick={() => void refreshStatus()}>{tr("重试")}</Button>
          </div>
        ) : loadingStatus && !status ? (
          <div className="py-6 text-center text-[11px] text-tx3">{tr("正在读取看门狗状态…")}</div>
        ) : (
          <div className="flex flex-col gap-3">
            {status?.ledger_health?.degraded && (
              <div
                role="alert"
                className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-danger/35 bg-danger/10 px-3 py-2 text-[11px] text-danger"
              >
                <div className="min-w-0">
                  <div className="font-semibold">
                    {tr("审计账本写入降级（已累计失败 {0} 次）", status.ledger_health.write_failures)}
                  </div>
                  <div className="mt-0.5 text-[10.5px] opacity-90">
                    {tr("安全防护策略仍在内存中生效，但近期安全事件未能写入数据库。请检查磁盘空间或数据库权限。")}
                    {status.ledger_health.last_error ? ` · ${status.ledger_health.last_error}` : ""}
                  </div>
                </div>
                <Button size="sm" onClick={() => void refreshStatus()}>{tr("重新检查")}</Button>
              </div>
            )}
            <div className={`flex flex-wrap items-start justify-between gap-3 rounded-lg border px-3 py-2.5 ${modeToneClass}`}>
              <div className="flex min-w-0 items-start gap-2.5">
                <ModeIcon size={16} strokeWidth={1.8} className="mt-0.5 flex-none" />
                <div className="min-w-0">
                  <div className="text-[12px] font-semibold">
                    {mode === "audit"
                      ? tr("当前仅记录告警，未启用拦截与脱敏")
                      : mode === "strict"
                        ? tr("严格纵深防护运行中")
                        : tr("默认保护模式运行中")}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10.5px] opacity-90">
                    <Lock size={11} strokeWidth={1.8} />
                    <span>{tr("宿主控制面强制执行 · 模型无法关闭或降级策略")}</span>
                  </div>
                </div>
              </div>
              <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-right text-[10.5px] sm:grid-cols-4">
                <div>
                  <div className="opacity-75">{tr("24h 脱敏")}</div>
                  <div className="font-mono text-[13px] font-semibold">{sum?.redacted_24h ?? 0}</div>
                </div>
                <div>
                  <div className="opacity-75">{tr("24h 阻止")}</div>
                  <div className="font-mono text-[13px] font-semibold">{sum?.blocked_24h ?? 0}</div>
                </div>
                <div>
                  <div className="opacity-75">{tr("待确认")}</div>
                  <div className="font-mono text-[13px] font-semibold">{sum?.approval_required_24h ?? 0}</div>
                </div>
                <div>
                  <div className="opacity-75">{tr("24h 标记")}</div>
                  <div className="font-mono text-[13px] font-semibold">{sum?.flagged_24h ?? 0}</div>
                </div>
              </div>
            </div>

            <div>
              <div className="mb-1.5 text-[11px] font-medium text-tx2">{tr("运行模式")}</div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                {MODE_OPTIONS.map((opt) => {
                  const active = mode === opt.value;
                  const ring = active
                    ? opt.tone === "amber"
                      ? "border-amber/55 bg-amber/10"
                      : opt.tone === "accent"
                        ? "border-accent/55 bg-accent/10"
                        : "border-teal/55 bg-teal/10"
                    : "border-line bg-bg/50 hover:bg-accent/6";
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      disabled={saving}
                      aria-pressed={active}
                      onClick={() => void handleSelectMode(opt.value)}
                      className={`flex flex-col items-start gap-1 rounded-lg border px-3 py-2 text-left transition-colors disabled:opacity-60 ${ring}`}
                    >
                      <div className="flex w-full items-center justify-between gap-2">
                        <span className="text-[11.5px] font-semibold text-tx">{opt.title()}</span>
                        {active && (
                          <Pill tone={opt.tone === "amber" ? "warn" : opt.tone === "accent" ? "accent" : "ok"}>
                            {tr("当前")}
                          </Pill>
                        )}
                      </div>
                      <p className="text-[10.5px] leading-relaxed text-tx3">{opt.desc()}</p>
                    </button>
                  );
                })}
              </div>
            </div>

            {cfg && (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <div className="flex items-start justify-between gap-3 rounded-lg border border-line bg-bg/50 px-3 py-2">
                  <div className="min-w-0">
                    <div className="text-[11px] font-medium text-tx">{tr("入站隔离与注入检测")}</div>
                    <p className="mt-0.5 text-[10px] leading-relaxed text-tx3">
                      {tr("清理零宽字符、HTML 注释与隐藏文本，标记疑似提示词注入。")}
                    </p>
                  </div>
                  <Switch
                    on={cfg.watchdog_inbound_isolation}
                    disabled={saving}
                    label={tr("入站隔离与注入检测")}
                    onToggle={() => void applyPatch({ watchdog_inbound_isolation: !cfg.watchdog_inbound_isolation })}
                  />
                </div>
                <div className="flex items-start justify-between gap-3 rounded-lg border border-line bg-bg/50 px-3 py-2">
                  <div className="min-w-0">
                    <div className="text-[11px] font-medium text-tx">{tr("高风险动作门禁")}</div>
                    <p className="mt-0.5 text-[10px] leading-relaxed text-tx3">
                      {tr("可选。开启后，未知工具及支付、凭据导出、安全变更、越权路径等动作需人工确认。默认关闭。")}
                    </p>
                  </div>
                  <Switch
                    on={cfg.watchdog_action_gate}
                    disabled={saving}
                    label={tr("高风险动作门禁")}
                    onToggle={() => void applyPatch({ watchdog_action_gate: !cfg.watchdog_action_gate })}
                  />
                </div>
                <div className="flex items-start justify-between gap-3 rounded-lg border border-line bg-bg/50 px-3 py-2">
                  <div className="min-w-0">
                    <div className="text-[11px] font-medium text-tx">{tr("个人敏感信息脱敏")}</div>
                    <p className="mt-0.5 text-[10px] leading-relaxed text-tx3">
                      {tr("脱敏邮箱、手机号与 Luhn 校验卡号；严格模式始终强制开启。")}
                    </p>
                  </div>
                  <Switch
                    on={mode === "strict" ? true : cfg.watchdog_redact_pii}
                    disabled={saving || mode === "strict"}
                    label={tr("个人敏感信息脱敏")}
                    onToggle={() => void applyPatch({ watchdog_redact_pii: !cfg.watchdog_redact_pii })}
                  />
                </div>
              </div>
            )}

            <div className="rounded-md border border-line bg-bg/40 px-3 py-2 text-[10.5px] leading-relaxed text-tx3">
              <div className="mb-1 font-medium text-tx2">{tr("基础策略说明")}</div>
              <ul className="list-disc space-y-0.5 pl-4">
                <li>{tr("策略由宿主控制面强制执行，提示词不是安全边界，模型无法调用工具关闭或降级保护。")}</li>
                <li>{tr("出口脱敏使用仅存在于内存作用域内的占位符（如 [EMAIL_A]），映射绝不写入日志、消息或数据库。")}</li>
                <li>{tr("提供纵深防护并降低泄露与注入风险，不承诺绝对零泄露；不启用 HTTPS 中间人解密代理。")}</li>
              </ul>
            </div>
          </div>
        )}
      </Panel>

      <Panel
        title={tr("脱敏事件账本")}
        extra={<span className="font-mono text-[10.5px] text-tx3">{tr("共 {0} 条", total)}</span>}
      >
        <div className="flex flex-col gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Select
              ariaLabel={tr("按方向筛选")}
              value={direction}
              onChange={(value) => {
                setDirection(value);
                setOffset(0);
              }}
              options={[
                { value: "", label: tr("全部方向") },
                { value: "outbound", label: tr("出口") },
                { value: "inbound", label: tr("入站") },
                { value: "gate", label: tr("门禁") },
                { value: "config", label: tr("策略") },
              ]}
              searchable={false}
              size="sm"
              className="w-[calc(50%-4px)] sm:w-[116px]"
            />
            <Select
              ariaLabel={tr("按动作筛选")}
              value={actionFilter}
              onChange={(value) => {
                setActionFilter(value);
                setOffset(0);
              }}
              options={[
                { value: "", label: tr("全部动作") },
                { value: "redacted", label: tr("已脱敏") },
                { value: "isolated", label: tr("已隔离") },
                { value: "blocked", label: tr("已阻止") },
                { value: "approval_required", label: tr("待人工确认") },
                { value: "restored_controlled", label: tr("受控还原") },
                { value: "denied_restore", label: tr("拒绝还原") },
                { value: "noticed", label: tr("风险提示") },
                { value: "flagged", label: tr("仅记录") },
                { value: "updated", label: tr("策略变更") },
              ]}
              searchable={false}
              size="sm"
              className="w-[calc(50%-4px)] sm:w-[128px]"
            />
            <form
              className="flex min-w-[180px] flex-1 items-center gap-1.5"
              onSubmit={(e) => {
                e.preventDefault();
                setQuery(searchInput.trim());
                setOffset(0);
              }}
            >
              <Input
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder={tr("搜索规则编号、类型或目标…")}
                className="h-7 flex-1 text-[11px]"
              />
              <Button size="sm" type="submit" className="max-sm:h-9">
                <Search size={12} strokeWidth={1.7} />
                {tr("搜索")}
              </Button>
              {(query || searchInput) && (
                <IconButton
                  label={tr("清空搜索")}
                  onClick={() => {
                    setSearchInput("");
                    setQuery("");
                    setOffset(0);
                  }}
                >
                  <X size={12} strokeWidth={1.7} />
                </IconButton>
              )}
            </form>
          </div>

          {ledgerError ? (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/30 bg-danger/8 px-3 py-2 text-[11px] text-danger">
              <span>{ledgerError}</span>
              <Button size="sm" onClick={() => void refreshLedger()}>{tr("重试")}</Button>
            </div>
          ) : loadingLedger && events.length === 0 ? (
            <div className="py-6 text-center text-[11px] text-tx3">{tr("正在加载事件账本…")}</div>
          ) : events.length === 0 ? (
            <EmptyState icon={Shield} title={tr("暂无看门狗事件")} desc={tr("账本仅记录脱敏后的规则编号、动作、目标与摘要哈希，不存储任何明文密钥。")} />
          ) : (
            <div className="jh-surface overflow-hidden rounded-[11px]">
              <div className="overflow-x-auto">
              <table className="w-full min-w-[680px] border-collapse text-left text-[11px]">
                <thead className="border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] text-[10px] text-tx3">
                  <tr className="whitespace-nowrap">
                    <th className="px-2.5 py-1.5 font-medium">{tr("时间")}</th>
                    <th className="px-2.5 py-1.5 font-medium">{tr("方向")}</th>
                    <th className="px-2.5 py-1.5 font-medium">{tr("动作")}</th>
                    <th className="px-2.5 py-1.5 font-medium">{tr("规则 / 类型")}</th>
                    <th className="px-2.5 py-1.5 font-medium">{tr("目标")}</th>
                    <th className="px-2.5 py-1.5 font-medium">{tr("摘要哈希")}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line">
                  {events.map((ev) => (
                    <tr key={ev.id} className="hover:bg-accent/5">
                      <td className="whitespace-nowrap px-2.5 py-1.5 font-mono text-[10px] text-tx3">
                        {fmtTimestamp(ev.ts)}
                      </td>
                      <td className="whitespace-nowrap px-2.5 py-1.5 text-tx2">{directionLabel(ev.direction)}</td>
                      <td className="whitespace-nowrap px-2.5 py-1.5">
                        <Pill tone={actionTone(ev.action)}>{actionLabel(ev.action)}</Pill>
                      </td>
                      <td className="px-2.5 py-1.5 font-mono text-[10px] text-tx">
                        {ev.rule_id || "—"}
                        {ev.data_type ? <span className="ml-1 text-tx3">({ev.data_type})</span> : null}
                      </td>
                      <td className="max-w-[200px] truncate px-2.5 py-1.5 font-mono text-[10px] text-tx2" title={ev.target}>
                        {ev.target || "—"}
                      </td>
                      <td className="whitespace-nowrap px-2.5 py-1.5 font-mono text-[10px] text-tx3">
                        {ev.digest_sha256 ? ev.digest_sha256.slice(0, 12) : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              </div>
              <PaginationBar
                page={Math.floor(offset / PAGE_SIZE) + 1}
                pageSize={PAGE_SIZE}
                total={total}
                disabled={loadingLedger}
                onPageChange={(nextPage) => setOffset(Math.max(0, nextPage - 1) * PAGE_SIZE)}
              />
            </div>
          )}
        </div>
      </Panel>
    </div>
  );
}

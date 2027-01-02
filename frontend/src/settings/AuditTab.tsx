import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, RefreshCw, Search, X } from "lucide-react";
import { ApiError, get } from "@/lib/api";
import { Button, EmptyState, IconButton, Input, Panel, Pill } from "@/components/ui/primitives";
import { PaginationBar } from "@/components/ui/PaginationBar";

const PAGE_SIZE = 60;

const KNOWN_CATEGORIES = [
  "auth",
  "vault",
  "approval",
  "document",
  "source",
  "source_exec",
  "ai_provider",
  "proxy_pool",
  "mail_vault",
  "mailbox",
  "mail_tag",
  "mail_site_usage",
  "notification",
  "remote_action",
  "backup",
  "sandbox_fs",
  "chat_upload",
  "agent_run",
  "run_folder",
  "watchdog",
  "resource_monitor",
  "browser_profile",
  "asset_ledger",
  "llm_routing",
  "source_schedule",
  "source_batch",
  "knowledge",
  "execution",
] as const;

export interface AuditLogRow {
  id: number;
  ts: number;
  category: string;
  action: string;
  detail: Record<string, unknown>;
}

interface AuditLogsPayload {
  logs: AuditLogRow[];
  total: number;
  categories: string[];
}

function categoryLabel(category: string): string {
  switch (category) {
    case "":
      return tr("全部");
    case "auth":
      return tr("认证");
    case "vault":
      return tr("保险库");
    case "approval":
      return tr("审批");
    case "document":
      return tr("文档");
    case "source":
      return tr("源码管理");
    case "source_exec":
      return tr("源码执行");
    case "ai_provider":
      return tr("模型");
    case "proxy_pool":
    case "proxy":
      return tr("代理池");
    case "mail_vault":
      return tr("邮箱库");
    case "maildesk":
      return tr("邮箱同步");
    case "mailbox":
    case "mail":
      return tr("邮箱租约");
    case "mail_tag":
      return tr("邮箱标签");
    case "mail_site_usage":
      return tr("站点占用");
    case "notification":
      return tr("通知");
    case "remote_action":
      return tr("远程审批");
    case "backup":
      return tr("备份恢复");
    case "sandbox_fs":
      return tr("工作空间");
    case "chat_upload":
      return tr("会话附件");
    case "agent_run":
      return tr("任务运行");
    case "run_folder":
      return tr("会话目录");
    case "system_update":
      return tr("系统更新");
    case "watchdog":
      return tr("系统看门狗");
    case "resource_monitor":
      return bilingual("资源监控", "Resources");
    case "browser_profile":
      return bilingual("浏览器配置", "Browser Profile");
    case "asset_ledger":
      return bilingual("资产台账", "Asset Ledger");
    case "llm_routing":
      return bilingual("模型路由", "LLM Routing");
    case "source_schedule":
      return bilingual("源码定时", "Cron Schedule");
    case "source_batch":
      return bilingual("批量作业", "Batch Jobs");
    case "knowledge":
      return bilingual("知识与技能", "Knowledge");
    case "execution":
      return bilingual("执行签收", "Execution");
    default:
      return category;
  }
}

function categoryTone(category: string): "ok" | "warn" | "err" | "idle" | "accent" {
  switch (category) {
    case "auth":
    case "system_update":
    case "watchdog":
    case "resource_monitor":
      return "accent";
    case "vault":
      return "warn";
    case "approval":
      return "ok";
    default:
      return "idle";
  }
}

function actionLabel(action: string): string {
  switch (action) {
    case "login":
    case "login_ok":
      return tr("登录");
    case "login_failed":
      return tr("登录失败");
    case "logout":
      return tr("退出登录");
    case "account_set":
      return tr("账号配置");
    case "reveal":
      return tr("查看明文");
    case "copy":
      return tr("复制");
    case "totp_code":
      return tr("生成动态码");
    case "card_cvv":
      return tr("获取银行卡 CVV");
    case "create":
      return tr("创建");
    case "upsert":
      return tr("保存");
    case "set_default":
      return tr("设为默认");
    case "update":
      return tr("更新");
    case "rename":
      return tr("重命名");
    case "delete":
      return tr("删除");
    case "import":
    case "import_maildesk_json":
      return tr("导入");
    case "lease":
      return tr("分配");
    case "approve":
      return tr("批准");
    case "reject":
      return tr("驳回");
    case "replace":
      return tr("替换");
    case "lock":
      return tr("锁定");
    case "cleanup":
      return tr("清理");
    case "cleanup_failed":
      return tr("清理失败");
    case "cleanup_skipped":
      return tr("跳过清理");
    case "set_account_tags":
      return tr("设置标签");
    case "batch_update":
      return tr("批量更新");
    case "report_status":
      return tr("上报状态");
    case "mark_unknown":
      return tr("标记待核实");
    case "release_lease":
      return tr("释放租约");
    case "reference_decision":
      return tr("远程授权决定");
    case "human_resume":
      return tr("远程人工恢复");
    case "export":
      return tr("导出");
    case "restore":
      return tr("恢复备份");
    case "upload":
      return tr("上传");
    case "password_changed":
      return tr("修改密码");
    case "update_meta":
      return tr("更新元信息");
    case "auto_cleanup_intermediate":
      return tr("自动清理中间文件");
    case "scrub_run_secrets":
      return tr("清洗会话敏感信息");
    case "source_exec_read":
      return tr("脚本读取凭据");
    case "create_cf_address":
      return tr("新建域名邮箱");
    case "sync_cf_addresses":
      return tr("同步域名邮箱");
    case "upsert_cf_provider":
      return tr("保存域名邮箱服务");
    case "delete_cf_provider":
      return tr("删除域名邮箱服务");
    case "test":
      return tr("测试");
    case "start":
      return tr("启动");
    case "finish":
      return tr("完成");
    case "sent":
      return tr("已发送");
    case "failed":
      return tr("失败");
    case "config_update":
      return tr("策略变更");
    case "leak_detected":
      return bilingual("检测到泄漏", "Leak detected");
    case "leaks_cleared":
      return bilingual("泄漏已消除", "Leaks cleared");
    case "reclaim":
      return bilingual("资源回收", "Reclaimed");
    case "fork":
      return bilingual("创建分支", "Forked");
    case "skill_import":
      return bilingual("导入技能", "Import skill");
    case "skill_toggle":
      return bilingual("切换技能", "Toggle skill");
    case "skill_delete":
      return bilingual("删除技能", "Delete skill");
    case "lifecycle":
      return bilingual("生命周期变更", "Lifecycle");
    case "signoff":
      return bilingual("执行签收", "Sign off");
    case "add_keys":
      return bilingual("添加密钥", "Add keys");
    case "update_key":
      return bilingual("更新密钥", "Update key");
    case "delete_key":
      return bilingual("删除密钥", "Delete key");
    case "batch_delete":
      return bilingual("批量删除", "Batch delete");
    case "batch_status":
      return bilingual("批量改状态", "Batch status");
    case "account_setup":
      return bilingual("初始化管理员", "Admin setup");
    case "setup_denied":
      return bilingual("拒绝初始化", "Setup denied");
    default:
      return action;
  }
}

function actionClass(action: string): string {
  switch (action) {
    case "failed":
    case "login_failed":
    case "cleanup_failed":
    case "reject":
    case "delete":
    case "delete_key":
    case "batch_delete":
    case "skill_delete":
    case "setup_denied":
      return "text-danger";
    case "reveal":
    case "copy":
    case "totp_code":
    case "card_cvv":
    case "lock":
    case "leak_detected":
      return "text-amber";
    case "approve":
    case "sent":
    case "login":
    case "login_ok":
    case "reclaim":
    case "leaks_cleared":
    case "signoff":
    case "account_setup":
      return "text-teal";
    default:
      return "text-tx";
  }
}

function fmtTimestamp(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "—";
  const ms = ts > 1e12 ? ts : ts * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatDetailValue(value: unknown): string {
  if (value === null) return "null";
  if (value === undefined) return "";
  if (typeof value === "string") return value.replace(/\s+/g, " ").trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function formatDetailPreview(detail: Record<string, unknown> | null | undefined, maxLen = 120): string {
  if (!detail || typeof detail !== "object") return "—";
  const entries = Object.entries(detail);
  if (!entries.length) return "—";
  const joined = entries.map(([key, val]) => `${key}=${formatDetailValue(val)}`).join(" ");
  if (joined.length <= maxLen) return joined;
  return `${joined.slice(0, maxLen - 1)}…`;
}

function formatDetailJson(detail: Record<string, unknown> | null | undefined): string {
  try {
    return JSON.stringify(detail ?? {}, null, 2);
  } catch {
    return String(detail ?? "");
  }
}

export function AuditTab() {
  const [logs, setLogs] = useState<AuditLogRow[]>([]);
  const [total, setTotal] = useState(0);
  const [serverCategories, setServerCategories] = useState<string[]>([]);
  const [category, setCategory] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [expandedIds, setExpandedIds] = useState<Record<number, boolean>>({});

  const isFirstSearchRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const reqSeqRef = useRef(0);

  useEffect(() => {
    if (isFirstSearchRef.current) {
      isFirstSearchRef.current = false;
      return;
    }
    const trimmed = searchInput.trim();
    const timer = window.setTimeout(() => {
      setDebouncedQuery(trimmed);
      setOffset(0);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const load = useCallback(async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++reqSeqRef.current;

    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (category) params.set("category", category);
      if (debouncedQuery) params.set("q", debouncedQuery);
      params.set("limit", String(PAGE_SIZE));
      params.set("offset", String(offset));

      const data = await get<Partial<AuditLogsPayload>>(
        `/api/system/audit-logs?${params.toString()}`,
        controller.signal
      );
      if (seq !== reqSeqRef.current) return;

      const nextLogs = Array.isArray(data?.logs) ? data.logs : [];
      const nextTotal = typeof data?.total === "number" && Number.isFinite(data.total) ? data.total : nextLogs.length;
      const nextCategories = Array.isArray(data?.categories) ? data.categories : [];

      if (offset > 0 && nextLogs.length === 0) {
        setOffset(nextTotal > 0 ? Math.max(0, Math.floor((nextTotal - 1) / PAGE_SIZE) * PAGE_SIZE) : 0);
        return;
      }

      setLogs(nextLogs);
      setTotal(nextTotal);
      setServerCategories(nextCategories);
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) return;
      if (seq !== reqSeqRef.current) return;
      const message =
        err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("审计日志读取失败");
      setLogs([]);
      setTotal(0);
      setError(message);
    } finally {
      if (seq === reqSeqRef.current) setLoading(false);
    }
  }, [category, debouncedQuery, offset]);

  useEffect(() => {
    void load();
    return () => {
      abortRef.current?.abort();
    };
  }, [load]);

  const categories = useMemo(() => {
    const seen = new Set<string>(KNOWN_CATEGORIES);
    const extras: string[] = [];
    for (const raw of serverCategories) {
      const trimmed = typeof raw === "string" ? raw.trim() : "";
      if (trimmed && !seen.has(trimmed)) {
        seen.add(trimmed);
        extras.push(trimmed);
      }
    }
    extras.sort();
    return ["", ...KNOWN_CATEGORIES, ...extras];
  }, [serverCategories]);

  const hasFilter = Boolean(category || debouncedQuery);

  function selectCategory(next: string) {
    if (next === category) return;
    setCategory(next);
    setOffset(0);
    setExpandedIds({});
  }

  function clearSearch() {
    setSearchInput("");
    setDebouncedQuery("");
    setOffset(0);
  }

  function clearFilters() {
    setCategory("");
    setSearchInput("");
    setDebouncedQuery("");
    setOffset(0);
    setExpandedIds({});
  }

  function toggleRow(id: number) {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  }

  return (
    <div className="flex flex-col gap-2.5">
      <Panel
        title={tr("安全审计日志")}
        extra={
          <span className="inline-flex items-center gap-1.5">
            <Pill tone="idle">{tr("{0} 条", total)}</Pill>
            <IconButton label={tr("刷新")} onClick={() => void load()} disabled={loading}>
              <RefreshCw size={13} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
            </IconButton>
          </span>
        }
        bodyClassName="p-0"
      >
        <div className="flex flex-col gap-2 border-b border-line px-2.5 py-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="flex min-w-0 flex-1 items-center gap-1 max-sm:flex-nowrap max-sm:overflow-x-auto max-sm:pb-1 sm:flex-wrap">
              {categories.map((cat) => {
                const active = category === cat;
                return (
                  <button
                    key={cat || "__all__"}
                    type="button"
                    onClick={() => selectCategory(cat)}
                    aria-pressed={active}
                    title={cat || undefined}
                    className={`h-[24px] shrink-0 whitespace-nowrap rounded-md border px-2 text-[10.5px] transition-colors ${
                      active
                        ? "border-accent/35 bg-accent/13 font-medium text-tx"
                        : "border-line bg-panel2 text-tx3 hover:text-tx2"
                    }`}
                  >
                    {categoryLabel(cat)}
                  </button>
                );
              })}
            </div>
            <div className="relative w-full sm:w-[220px]">
              <Search
                size={13}
                strokeWidth={1.7}
                className="pointer-events-none absolute top-1/2 left-2 -translate-y-1/2 text-tx3"
              />
              <Input
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder={tr("搜索动作或详情…")}
                aria-label={tr("搜索动作或详情…")}
                className="pr-7 pl-7"
              />
              {searchInput && (
                <button
                  type="button"
                  onClick={clearSearch}
                  aria-label={tr("清空搜索")}
                  title={tr("清空搜索")}
                  className="absolute top-1/2 right-1.5 grid h-5 w-5 -translate-y-1/2 place-items-center rounded text-tx3 transition-colors hover:bg-accent/10 hover:text-tx"
                >
                  <X size={12} strokeWidth={1.7} />
                </button>
              )}
            </div>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-2 border-b border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger"
          >
            <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{error}</span>
            <Button size="sm" onClick={() => void load()}>
              {tr("重试")}
            </Button>
          </div>
        )}

        <div className="overflow-x-auto">
          <table className="w-full min-w-[700px] table-fixed border-collapse text-left">
            <colgroup>
              <col style={{ width: 28 }} />
              <col style={{ width: 148 }} />
              <col style={{ width: 112 }} />
              <col style={{ width: 128 }} />
              <col />
            </colgroup>
            <thead>
              <tr className="h-9 whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] text-[10px] font-semibold tracking-wide text-tx3">
                <th className="px-1.5" />
                <th className="px-2">{tr("时间")}</th>
                <th className="px-2">{tr("分类")}</th>
                <th className="px-2">{tr("动作")}</th>
                <th className="px-2">{tr("详情")}</th>
              </tr>
            </thead>
            <tbody className={loading && logs.length ? "opacity-60 transition-opacity" : undefined}>
              {loading && !logs.length && (
                <tr>
                  <td colSpan={5} className="py-10 text-center text-[11px] text-tx3">
                    {tr("正在读取审计日志…")}
                  </td>
                </tr>
              )}
              {!loading && !logs.length && (
                <tr>
                  <td colSpan={5}>
                    <EmptyState
                      icon={Search}
                      title={hasFilter ? tr("没有匹配的审计日志") : tr("暂无审计日志")}
                      desc={
                        hasFilter
                          ? tr("可清除筛选后重试。")
                          : tr("登录、保险库访问、审批与系统变更记录会显示在这里。")
                      }
                    >
                      {hasFilter && (
                        <Button size="sm" onClick={clearFilters}>
                          {tr("清除筛选")}
                        </Button>
                      )}
                    </EmptyState>
                  </td>
                </tr>
              )}
              {logs.map((row) => {
                const expanded = Boolean(expandedIds[row.id]);
                const preview = formatDetailPreview(row.detail, 120);
                return (
                  <Fragment key={row.id}>
                    <tr
                      onClick={() => toggleRow(row.id)}
                      className={`cursor-pointer border-b border-line transition-colors hover:bg-accent/6 ${
                        expanded ? "bg-accent/5" : ""
                      }`}
                    >
                      <td className="px-1.5 py-1.5 align-middle">
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            toggleRow(row.id);
                          }}
                          aria-expanded={expanded}
                          aria-label={expanded ? tr("收起详情") : tr("展开详情")}
                          className="grid h-5 w-5 place-items-center rounded text-tx3 transition-colors hover:bg-accent/10 hover:text-tx"
                        >
                          {expanded ? (
                            <ChevronDown size={13} strokeWidth={1.7} />
                          ) : (
                            <ChevronRight size={13} strokeWidth={1.7} />
                          )}
                        </button>
                      </td>
                      <td className="whitespace-nowrap px-2 py-1.5 align-middle font-mono text-[10px] text-tx3">
                        {fmtTimestamp(row.ts)}
                      </td>
                      <td className="overflow-hidden px-2 py-1.5 align-middle" title={row.category}>
                        <Pill tone={categoryTone(row.category)} className="max-w-full overflow-hidden">
                          <span className="truncate">{categoryLabel(row.category)}</span>
                        </Pill>
                      </td>
                      <td className="overflow-hidden px-2 py-1.5 align-middle">
                        <span
                          className={`block truncate text-[11px] font-medium ${actionClass(row.action)}`}
                          title={row.action}
                        >
                          {actionLabel(row.action)}
                        </span>
                      </td>
                      <td className="truncate px-2 py-1.5 align-middle font-mono text-[10px] text-tx2" title={preview}>
                        {preview}
                      </td>
                    </tr>
                    {expanded && (
                      <tr className="border-b border-line bg-panel2/60">
                        <td colSpan={5} className="px-3 py-2">
                          <div className="mb-1.5 flex flex-wrap items-center gap-2 font-mono text-[9.5px] text-tx3">
                            <span>#{row.id}</span>
                            <span>·</span>
                            <span>{row.category}</span>
                            <span>·</span>
                            <span>{row.action}</span>
                          </div>
                          <pre className="max-h-56 overflow-auto rounded-md border border-line bg-bg px-2.5 py-2 font-mono text-[10px] leading-relaxed text-tx2">
                            {formatDetailJson(row.detail)}
                          </pre>
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>

        <PaginationBar
          page={Math.floor(offset / PAGE_SIZE) + 1}
          pageSize={PAGE_SIZE}
          total={total}
          disabled={loading}
          onPageChange={(nextPage) => setOffset(Math.max(0, nextPage - 1) * PAGE_SIZE)}
        />
      </Panel>
    </div>
  );
}

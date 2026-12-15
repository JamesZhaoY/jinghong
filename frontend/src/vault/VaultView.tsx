import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Eye, Lock, Pencil, Plus, RefreshCw, Search, Trash2 } from "lucide-react";
import { ApiError, del, get, listOf, patch, post } from "@/lib/api";
import type { VaultEntry } from "@/lib/types";
import { copyAsyncText, copyText, fmtDay } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { Button, EmptyState, IconButton, Input, Pill, Segment, Textarea } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { SecretCell, useSecretReveal } from "@/components/SecretReveal";
import { TotpCodeCell } from "@/components/TotpCodeCell";
import { KIND_LABEL, STATUS_LABEL, STATUS_TONE, VAULT_KINDS, VAULT_STATUSES, siteInitial } from "./vaultMeta";
import type { VaultKind, VaultStatus } from "./vaultMeta";

interface SiteRow {
  site: string;
  count: number;
  last_updated: number;
}

interface FormState {
  id: string;
  site: string;
  kind: VaultKind;
  label: string;
  account: string;
  secret: string;
  note: string;
  status: VaultStatus;
}

const emptyForm = (site = ""): FormState => ({
  id: "",
  site,
  kind: "account",
  label: "",
  account: "",
  secret: "",
  note: "",
  status: "active",
});

export function VaultView() {
  const [entries, setEntries] = useState<VaultEntry[]>([]);
  const [sites, setSites] = useState<SiteRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [site, setSite] = useState("");
  const [kind, setKind] = useState<"all" | VaultKind>("all");
  const [query, setQuery] = useState("");
  const [siteQuery, setSiteQuery] = useState("");
  const [form, setForm] = useState<FormState | null>(null);
  const [saving, setSaving] = useState(false);
  const [reviewId, setReviewId] = useState("");
  const [copyingId, setCopyingId] = useState("");
  const [copiedId, setCopiedId] = useState("");
  const [highlightId, setHighlightId] = useState("");
  const copiedTimerRef = useRef<number | null>(null);
  const highlightTimerRef = useRef<number | null>(null);
  const focusSeqRef = useRef(0);
  const tableRef = useRef<HTMLTableElement | null>(null);
  const focusedVault = useUi((s) => s.focusedVault);
  const secret = useSecretReveal();
  const { confirm, confirmNode } = useConfirm();

  useEffect(() => {
    if (!focusedVault) return;
    const targetId = focusedVault.id;
    useUi.getState().clearFocusedVault();
    const seq = ++focusSeqRef.current;
    setKind("all");
    setQuery("");
    get<{ entry?: VaultEntry }>(`/api/vault/entries/${encodeURIComponent(targetId)}`)
      .then((data) => {
        if (seq !== focusSeqRef.current) return;
        const entry = data?.entry;
        if (!entry) {
          setSite("");
          setHighlightId("");
          toast(tr("该保险库条目不存在或已被删除"), true);
          return;
        }
        setSite(entry.site || "");
        setHighlightId(entry.id);
        if (highlightTimerRef.current !== null) window.clearTimeout(highlightTimerRef.current);
        highlightTimerRef.current = window.setTimeout(() => setHighlightId(""), 4500);
      })
      .catch((err) => {
        if (seq !== focusSeqRef.current) return;
        setSite("");
        setHighlightId("");
        if (err instanceof ApiError && err.status === 404) {
          toast(tr("该保险库条目不存在或已被删除"), true);
        } else {
          toast(err instanceof ApiError ? err.detail : tr("保险库读取失败"), true);
        }
      });
  }, [focusedVault]);

  useEffect(() => {
    if (!highlightId || loading) return;
    const row = tableRef.current?.querySelector<HTMLElement>(`[data-vault-row="${highlightId.replace(/"/g, '\\"')}"]`);
    row?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [highlightId, loading, entries]);

  useEffect(() => {
    return () => {
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
      if (highlightTimerRef.current !== null) window.clearTimeout(highlightTimerRef.current);
    };
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (site) params.set("site", site);
      if (kind !== "all") params.set("kind", kind);
      if (query.trim()) params.set("q", query.trim());
      const qs = params.toString();
      const [entriesData, sitesData] = await Promise.all([
        get<unknown>(`/api/vault/entries${qs ? `?${qs}` : ""}`),
        get<unknown>("/api/vault/sites").catch(() => ({ sites: [] })),
      ]);
      setEntries(listOf<VaultEntry>(entriesData, ["entries", "items"]));
      setSites(listOf<SiteRow>(sitesData, ["sites", "items"]));
    } catch (err) {
      const message = err instanceof ApiError ? err.detail : tr("保险库读取失败");
      setError(message);
    } finally {
      setLoading(false);
    }
  }, [site, kind, query]);

  useEffect(() => {
    const t = window.setTimeout(load, query ? 220 : 0);
    return () => window.clearTimeout(t);
  }, [load, query]);

  const filteredSites = useMemo(() => {
    const q = siteQuery.trim().toLowerCase();
    if (!q) return sites;
    return sites.filter((s) => s.site.toLowerCase().includes(q));
  }, [sites, siteQuery]);

  const totalCount = useMemo(() => sites.reduce((sum, s) => sum + s.count, 0), [sites]);

  const reveal = async (entry: VaultEntry) => {
    setReviewId(entry.id);
  };

  const doReveal = async () => {
    const entry = entries.find((e) => e.id === reviewId);
    if (!entry) return;
    setReviewId("");
    try {
      const data = await post<{ entry?: VaultEntry; secret?: string }>(
        `/api/vault/entries/${encodeURIComponent(entry.id)}/reveal`,
        { confirm: true }
      );
      const revealed = data?.secret ?? (data?.entry as Record<string, unknown> | undefined)?.secret;
      secret.show(entry.id, String(revealed ?? tr("（空）")));
      toast(tr("已显示密钥，8 秒后自动隐藏"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("密钥读取失败"), true);
    }
  };

  const copySecret = async (entry: VaultEntry) => {
    if (copyingId) return;
    const alreadyShown = secret.shown[entry.id];
    setCopyingId(entry.id);
    try {
      let ok = false;
      if (typeof alreadyShown === "string") {
        ok = await copyText(alreadyShown);
      } else {
        ok = await copyAsyncText(async () => {
          const data = await post<{ entry?: VaultEntry; secret?: string }>(
            `/api/vault/entries/${encodeURIComponent(entry.id)}/reveal`,
            { confirm: true, purpose: "copy" }
          );
          const revealed = data?.secret ?? (data?.entry as Record<string, unknown> | undefined)?.secret;
          const value = String(revealed ?? "");
          if (!value) throw new Error(tr("该条目密钥为空"));
          return value;
        });
      }
      if (!ok) {
        toast(tr("复制失败，请检查浏览器剪贴板权限"), true);
        return;
      }
      setCopiedId(entry.id);
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = window.setTimeout(() => {
        setCopiedId((cur) => (cur === entry.id ? "" : cur));
      }, 1800);
      toast(typeof alreadyShown === "string" ? tr("已复制密钥") : tr("已复制密钥（未显示明文）"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("密钥读取失败"), true);
    } finally {
      setCopyingId("");
    }
  };

  const lock = async () => {
    const ok = await confirm({
      title: tr("立即锁定保险库？"),
      text: tr("锁定后所有已显示的密钥会立刻隐藏，再次查看需重新二次确认。"),
      okText: tr("锁定"),
      tone: "primary",
    });
    if (!ok) return;
    try {
      await post("/api/vault/lock");
      secret.hideAll();
      window.dispatchEvent(new Event("jh:hide-secrets"));
      toast(tr("保险库已锁定"));
    } catch {
      toast(tr("锁定失败，请重试"), true);
    }
  };

  const remove = async (entry: VaultEntry) => {
    const ok = await confirm({
      title: tr("删除这条凭据？"),
      text: tr("{0} · {1} 将被永久删除。", entry.site || tr("未标站点"), entry.label || tr("未命名条目")),
      okText: tr("删除"),
    });
    if (!ok) return;
    try {
      await del(`/api/vault/entries/${encodeURIComponent(entry.id)}`);
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("删除失败"), true);
    }
  };

  const openEdit = (entry?: VaultEntry) => {
    if (!entry) {
      setForm(emptyForm(site));
      return;
    }
    setForm({
      id: entry.id,
      site: entry.site || "",
      kind: (VAULT_KINDS as readonly string[]).includes(entry.kind) ? (entry.kind as VaultKind) : "account",
      label: entry.label || "",
      account: entry.account || "",
      secret: "",
      note: entry.note || "",
      status: (VAULT_STATUSES as readonly string[]).includes(entry.status)
        ? (entry.status as VaultStatus)
        : "active",
    });
  };

  const save = async () => {
    if (!form) return;
    if (!form.site.trim()) return toast(tr("请填写站点"), true);
    if (!form.label.trim()) return toast(tr("请填写条目名称"), true);
    if (!form.id && !form.secret.trim()) return toast(tr("新增凭据需填写密钥值"), true);
    setSaving(true);
    try {
      const body: Record<string, unknown> = {
        site: form.site.trim(),
        kind: form.kind,
        label: form.label.trim(),
        account: form.account.trim(),
        note: form.note.trim(),
        status: form.status,
      };
      if (form.secret.trim()) body.secret = form.secret;
      if (form.id) {
        await patch(`/api/vault/entries/${encodeURIComponent(form.id)}`, body);
        toast(tr("凭据已更新"));
      } else {
        await post("/api/vault/entries", body);
        toast(tr("凭据已保存"));
      }
      setForm(null);
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("保存失败"), true);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[196px_minmax(0,1fr)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[auto_minmax(0,1fr)]">
      <aside className="flex min-h-0 flex-col gap-2 overflow-auto border-r border-line bg-panel p-2.5 max-[980px]:overflow-visible max-[980px]:border-r-0 max-[980px]:border-b" aria-label={tr("站点筛选")}>
        <label className="flex h-[27px] w-full flex-none items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3">
          <Search size={13} strokeWidth={1.7} />
          <input
            className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
            placeholder={tr("搜索站点")}
            value={siteQuery}
            onChange={(e) => setSiteQuery(e.target.value)}
            aria-label={tr("搜索站点")}
          />
        </label>
        <div className="flex min-h-0 flex-col gap-1.5 max-[980px]:flex-row max-[980px]:items-center max-[980px]:overflow-x-auto max-[980px]:pb-0.5">
          <button
            type="button"
            onClick={() => setSite("")}
            className={`flex w-full flex-none items-center gap-2 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-accent/8 max-[980px]:w-auto ${site ? "" : "bg-accent/13"}`}
          >
            <span className="grid h-[19px] w-[19px] flex-none place-items-center rounded-[5px] border border-line bg-elev text-[9px] text-tx2">{tr("全")}</span>
            <span className="min-w-0 flex-1">
              <b className="block truncate text-[11px] font-medium">{tr("全部站点")}</b>
              <small className="text-[9.5px] text-tx3">{tr("{0} 条凭据", totalCount)}</small>
            </span>
          </button>
          {filteredSites.map((s) => (
            <button
              key={s.site}
              type="button"
              onClick={() => setSite(s.site === site ? "" : s.site)}
              className={`flex w-full flex-none items-center gap-2 rounded-md px-2 py-1.5 text-left transition-colors hover:bg-accent/8 max-[980px]:w-auto ${site === s.site ? "bg-accent/13" : ""}`}
              title={s.site}
            >
              <span className="grid h-[19px] w-[19px] flex-none place-items-center rounded-[5px] border border-line bg-elev text-[9px] text-tx2">
                {siteInitial(s.site)}
              </span>
              <span className="min-w-0 flex-1">
                <b className="block truncate text-[11px] font-medium">{s.site || tr("未标站点")}</b>
                <small className="text-[9.5px] text-tx3">
                  {tr("{0} 条", s.count)} · {fmtDay(s.last_updated)}
                </small>
              </span>
            </button>
          ))}
          {!filteredSites.length && !loading && (
            <p className="px-2 py-1 text-[10px] text-tx3">{sites.length ? tr("没有匹配的站点") : tr("尚无站点记录")}</p>
          )}
        </div>
      </aside>

      <div className="mx-auto flex w-full max-w-[1180px] flex-1 flex-col gap-3 overflow-auto p-5 max-[720px]:p-3">
        <div className="flex flex-wrap items-end gap-2.5">
          <div className="min-w-0">
            <h2 className="text-[17px] font-semibold tracking-[-.01em]">{tr("保险库")}</h2>
            <p className="mt-0.5 text-[11px] text-tx3">{tr("账号与密钥集中保管，明文默认隐藏，读取必留审计。")}</p>
          </div>
          <span className="flex-1" />
          <Button size="sm" onClick={lock}>
            <Lock size={13} strokeWidth={1.7} />
            {tr("立即锁定")}
          </Button>
          <Button size="sm" variant="primary" onClick={() => openEdit()}>
            <Plus size={13} strokeWidth={1.7} />
            {tr("新增凭据")}
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Segment
            value={kind}
            onChange={(v) => setKind(v)}
            options={[{ value: "all" as const, label: tr("全部") }, ...VAULT_KINDS.map((k) => ({ value: k, label: KIND_LABEL[k] }))]}
          />
          <span className="flex-1" />
          <label className="flex h-[27px] w-[190px] items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3">
            <Search size={13} strokeWidth={1.7} />
            <input
              className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
              placeholder={tr("搜索标签 / 账号")}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label={tr("搜索凭据")}
            />
          </label>
          <IconButton label={tr("刷新")} onClick={load}>
            <RefreshCw size={14} strokeWidth={1.7} />
          </IconButton>
        </div>

        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
            {error}
            <button type="button" className="ml-2 underline" onClick={load}>
              {tr("重试")}
            </button>
          </div>
        )}

        <p className="text-[10px] text-tx3 min-[720px]:hidden">{tr("左右滑动查看凭据详情和操作")}</p>
        <div className="min-w-0 overflow-auto rounded-[9px] border border-line bg-panel">
          <table ref={tableRef} className="w-full table-fixed border-collapse text-left" style={{ minWidth: 780 }}>
            <colgroup>
              <col style={{ width: "24%" }} />
              <col style={{ width: 92 }} />
              <col style={{ width: "20%" }} />
              <col style={{ width: 208 }} />
              <col style={{ width: 74 }} />
              <col style={{ width: 64 }} />
              <col style={{ width: 80 }} />
            </colgroup>
            <thead>
              <tr className="h-8 bg-accent/5 text-[9.5px] font-semibold tracking-[.04em] text-tx3">
                <th className="px-2.5 font-semibold">{tr("站点 / 凭据")}</th>
                <th className="px-2.5 font-semibold">{tr("类型")}</th>
                <th className="px-2.5 font-semibold">{tr("账号标识")}</th>
                <th className="px-2.5 font-semibold">{tr("密钥值")}</th>
                <th className="px-2.5 font-semibold">{tr("状态")}</th>
                <th className="px-2.5 font-semibold">{bilingual("更新", "Updated")}</th>
                <th className="px-2.5">
                  <span className="absolute h-px w-px overflow-hidden whitespace-nowrap">{tr("操作")}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {loading && (
                <tr>
                  <td colSpan={7} className="h-24 text-center text-[11px] text-tx3">
                    {tr("正在读取保险库…")}
                  </td>
                </tr>
              )}
              {!loading && !entries.length && (
                <tr>
                  <td colSpan={7}>
                    <EmptyState
                      title={site || kind !== "all" || query ? tr("没有符合条件的凭据") : tr("保险库还是空的")}
                      desc={site || kind !== "all" || query ? tr("可清除筛选后重试。") : tr("点击右上角「新增凭据」添加第一条记录。")}
                    />
                  </td>
                </tr>
              )}
              {!loading &&
                entries.map((entry) => (
                  <tr
                    key={entry.id}
                    data-vault-row={entry.id}
                    className={
                      highlightId === entry.id
                        ? "border-t border-line align-middle bg-amber/10 ring-1 ring-inset ring-amber/35 transition-colors"
                        : "border-t border-line align-middle transition-colors hover:bg-accent/5"
                    }
                  >
                    <td className="h-[46px] px-2.5">
                      <span className="block truncate text-[11.5px] text-tx" title={entry.label || tr("未命名条目")}>
                        {entry.label || tr("未命名条目")}
                      </span>
                      <span className="mt-px block truncate text-[9.5px] text-tx3" title={`${entry.site || tr("未标站点")}${entry.note ? ` · ${entry.note}` : ""}`}>
                        {entry.site || tr("未标站点")}
                        {entry.note ? ` · ${entry.note}` : ""}
                      </span>
                    </td>
                    <td className="px-2.5">
                      <Pill tone="idle">{KIND_LABEL[entry.kind] ?? entry.kind}</Pill>
                    </td>
                    <td className="truncate px-2.5 font-mono text-[10.5px]" title={entry.account || "—"}>
                      {entry.account || "—"}
                    </td>
                    <td className="px-2.5">
                      {entry.kind === "totp" ? (
                        <TotpCodeCell
                          entryId={entry.id}
                          label={entry.label || tr("2FA 令牌")}
                          seedValue={secret.shown[entry.id]}
                          seedSecondsLeft={secret.remaining[entry.id]}
                          onRevealSeed={() => reveal(entry)}
                          onHideSeed={() => secret.hide(entry.id)}
                        />
                      ) : (
                        <SecretCell
                          value={secret.shown[entry.id]}
                          secondsLeft={secret.remaining[entry.id]}
                          onReveal={() => reveal(entry)}
                          onHide={() => secret.hide(entry.id)}
                          onCopy={() => void copySecret(entry)}
                          copied={copiedId === entry.id}
                          copying={copyingId === entry.id}
                          label={tr("{0}的密钥", entry.label || tr("凭据"))}
                        />
                      )}
                    </td>
                    <td className="px-2.5">
                      <Pill tone={STATUS_TONE[entry.status] ?? "idle"}>{STATUS_LABEL[entry.status] ?? entry.status}</Pill>
                    </td>
                    <td className="px-2.5 font-mono text-[10px] text-tx3">{fmtDay(entry.updated_at)}</td>
                    <td className="px-2.5">
                      <div className="flex justify-end gap-0.5">
                        <IconButton label={tr("编辑 {0}", entry.label || tr("凭据"))} onClick={() => openEdit(entry)}>
                          <Pencil size={13} strokeWidth={1.7} />
                        </IconButton>
                        <IconButton
                          label={tr("删除 {0}", entry.label || tr("凭据"))}
                          onClick={() => remove(entry)}
                          className="hover:bg-danger/12 hover:text-danger"
                        >
                          <Trash2 size={13} strokeWidth={1.7} />
                        </IconButton>
                      </div>
                    </td>
                  </tr>
                ))}
            </tbody>
          </table>
          <div className="flex h-8 items-center gap-2 border-t border-line px-2.5 text-[9.5px] text-tx3">
            <span>{tr("显示 {0} 条", entries.length)}</span>
            <span>·</span>
            <span>{tr("密钥值从不写入会话记录")}</span>
            {Object.keys(secret.shown).length > 0 && (
              <span className="ml-auto inline-flex items-center gap-1 text-amber">
                <Eye size={12} strokeWidth={1.7} />
                {tr("有 {0} 条正在显示明文", Object.keys(secret.shown).length)}
              </span>
            )}
          </div>
        </div>

        {reviewId && (
          <Dialog
            open
            onClose={() => setReviewId("")}
            title={tr("显示这份凭据的密钥值？")}
            description={tr("明文会显示 8 秒并自动隐藏，本次操作会写入审计日志。请确认当前环境无旁观者或录屏。")}
            footer={
              <>
                <Button size="sm" onClick={() => setReviewId("")}>
                  {tr("取消")}
                </Button>
                <Button size="sm" variant="amber" onClick={doReveal}>
                  {tr("确认显示")}
                </Button>
              </>
            }
          />
        )}

        <Dialog
          open={Boolean(form)}
          onClose={() => (saving ? undefined : setForm(null))}
          width={480}
          title={form?.id ? tr("编辑保险库凭据") : tr("新增保险库凭据")}
          description={form?.id ? tr("密钥值留空表示不修改；填写后将覆盖原密文。") : tr("原文仅以密文保存，不会进入聊天记录或文档。")}
          footer={
            <>
              <Button size="sm" onClick={() => setForm(null)} disabled={saving}>
                {tr("取消")}
              </Button>
              <Button size="sm" variant="primary" onClick={save} disabled={saving}>
                {saving ? tr("保存中…") : tr("保存")}
              </Button>
            </>
          }
        >
          {form && (
            <div className="mt-2 grid grid-cols-2 gap-2">
              <label className="col-span-2 flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("站点")}</span>
                <Input value={form.site} onChange={(e) => setForm({ ...form, site: e.target.value })} placeholder="example.com" />
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("类型")}</span>
                <select
                  className="h-[29px] rounded-md border border-line-strong bg-bg px-2 text-[11.5px]"
                  value={form.kind}
                  onChange={(e) => setForm({ ...form, kind: e.target.value as VaultKind })}
                >
                  {VAULT_KINDS.map((k) => (
                    <option key={k} value={k}>
                      {KIND_LABEL[k]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("状态")}</span>
                <select
                  className="h-[29px] rounded-md border border-line-strong bg-bg px-2 text-[11.5px]"
                  value={form.status}
                  onChange={(e) => setForm({ ...form, status: e.target.value as VaultStatus })}
                >
                  {VAULT_STATUSES.map((s) => (
                    <option key={s} value={s}>
                      {STATUS_LABEL[s]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="col-span-2 flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("条目名称")}</span>
                <Input value={form.label} onChange={(e) => setForm({ ...form, label: e.target.value })} placeholder={tr("主账号 / 控制台访问")} />
              </label>
              <label className="col-span-2 flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("账号标识")}</span>
                <Input
                  value={form.account}
                  onChange={(e) => setForm({ ...form, account: e.target.value })}
                  placeholder={tr("邮箱、用户名或 Key 名称（不含密钥）")}
                />
              </label>
              <label className="col-span-2 flex flex-col gap-1">
                <span className="text-[10px] text-tx3">
                  {form.kind === "totp" ? tr("TOTP 密钥 / otpauth:// 链接") : tr("密钥值")}
                </span>
                <Input
                  type="password"
                  autoComplete="new-password"
                  value={form.secret}
                  onChange={(e) => setForm({ ...form, secret: e.target.value })}
                  placeholder={
                    form.id
                      ? tr("留空表示不修改")
                      : form.kind === "totp"
                        ? tr("粘贴 Base32 密钥或 otpauth://totp/... 链接")
                        : tr("密码 / API Key / Token")
                  }
                />
              </label>
              <label className="col-span-2 flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("备注")}</span>
                <Textarea rows={3} value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} placeholder={tr("用途、环境、有效期等非敏感说明")} />
              </label>
            </div>
          )}
        </Dialog>

        {confirmNode}
      </div>
    </div>
  );
}

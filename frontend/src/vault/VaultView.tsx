import { tr } from "@/i18n";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CreditCard, Eye, EyeOff, FileText, Lock, MessageSquarePlus, Pencil, Plus, RefreshCw, Search, ShieldCheck, Trash2 } from "lucide-react";
import { ApiError, del, get, listOf, patch, post } from "@/lib/api";
import { lazyRetry } from "@/lib/lazyRetry";
import type { BankCardSecret, VaultEntry } from "@/lib/types";
import { copyAsyncText, copyText, fmtDay } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { Button, Checkbox, EmptyState, IconButton, Input, Pill, Segment, Select, Textarea } from "@/components/ui/primitives";
import { PaginationBar } from "@/components/ui/PaginationBar";
import { useTopbarSlot } from "@/shell/topbarSlot";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { SecretCell, useSecretReveal } from "@/components/SecretReveal";
import { TotpCodeCell } from "@/components/TotpCodeCell";
import { BankCardCell, type BankCardCopyField } from "@/components/BankCardCell";
import { KIND_LABEL, STATUS_LABEL, STATUS_TONE, VAULT_KINDS, VAULT_STATUSES, siteInitial } from "./vaultMeta";
import type { VaultKind, VaultStatus } from "./vaultMeta";

const AssetLedgerView = lazyRetry(() => import("./AssetLedgerView").then((m) => ({ default: m.AssetLedgerView })));

interface SiteRow {
  site: string;
  count: number;
  last_updated: number;
}

interface FormState {
  id: string;
  originalKind?: VaultKind;
  site: string;
  kind: VaultKind;
  label: string;
  account: string;
  secret: string;
  card_number: string;
  card_expiry: string;
  card_cvv: string;
  card_masked: string;
  note: string;
  status: VaultStatus;
}

const emptyForm = (site = ""): FormState => ({
  id: "",
  originalKind: undefined,
  site,
  kind: "account",
  label: "",
  account: "",
  secret: "",
  card_number: "",
  card_expiry: "",
  card_cvv: "",
  card_masked: "",
  note: "",
  status: "active",
});

function parseRevealedCard(raw: string | undefined): BankCardSecret | undefined {
  if (typeof raw !== "string" || !raw.startsWith("{")) return undefined;
  try {
    const obj = JSON.parse(raw) as Partial<BankCardSecret>;
    if (!obj || typeof obj !== "object" || typeof obj.card_number !== "string") return undefined;
    return {
      card_number: obj.card_number,
      card_number_formatted: String(obj.card_number_formatted || obj.card_number),
      expiry: String(obj.expiry || ""),
      cvv: String(obj.cvv || ""),
    };
  } catch {
    return undefined;
  }
}

function formatExpiryInput(next: string, prev: string): string {
  const trimmed = next.trim();
  // Normalize pasted ISO / full-year formats like `2028-08`, `2028 / 08`, `08 / 2028`, `082028`, `202808`
  const isoMatch = /^(\d{4})\s*[/\-.\s]\s*(\d{1,2})$/.exec(trimmed);
  if (isoMatch) {
    const yyyy = Number(isoMatch[1]);
    const mm = Number(isoMatch[2]);
    if (yyyy >= 2000 && yyyy <= 2099 && mm >= 1 && mm <= 12) {
      return `${String(mm).padStart(2, "0")}/${String(yyyy % 100).padStart(2, "0")}`;
    }
  }
  const myFullMatch = /^(\d{1,2})\s*[/\-.\s]\s*(\d{4})$/.exec(trimmed);
  if (myFullMatch) {
    const mm = Number(myFullMatch[1]);
    const yyyy = Number(myFullMatch[2]);
    if (yyyy >= 2000 && yyyy <= 2099 && mm >= 1 && mm <= 12) {
      return `${String(mm).padStart(2, "0")}/${String(yyyy % 100).padStart(2, "0")}`;
    }
  }
  const digitsOnly = trimmed.replace(/\D/g, "");
  if (digitsOnly.length === 6 && !trimmed.includes("/")) {
    const head4 = Number(digitsOnly.slice(0, 4));
    const tail4 = Number(digitsOnly.slice(2));
    if (head4 >= 2000 && head4 <= 2099) {
      const mm = Number(digitsOnly.slice(4));
      if (mm >= 1 && mm <= 12) return `${String(mm).padStart(2, "0")}/${digitsOnly.slice(2, 4)}`;
    } else if (tail4 >= 2000 && tail4 <= 2099) {
      const mm = Number(digitsOnly.slice(0, 2));
      if (mm >= 1 && mm <= 12) return `${String(mm).padStart(2, "0")}/${digitsOnly.slice(4)}`;
    }
  }
  const cleaned = next.replace(/[^\d/]/g, "").replace(/\/{2,}/g, "/");
  // Single-character deletion bypasses auto-slash so users can backspace cleanly across `/`
  if (next.length === prev.length - 1) return cleaned.slice(0, 7);
  if (/^\d{2}$/.test(cleaned) && !prev.endsWith("/")) return `${cleaned}/`;
  if (/^\d{4}$/.test(cleaned)) return `${cleaned.slice(0, 2)}/${cleaned.slice(2)}`;
  const slashIdx = cleaned.indexOf("/");
  if (slashIdx >= 0) {
    const left = cleaned.slice(0, slashIdx).slice(0, 2);
    const right = cleaned.slice(slashIdx + 1).replace(/\//g, "").slice(0, 4);
    return `${left}/${right}`;
  }
  return cleaned.slice(0, 7);
}

export function VaultView() {
  const localeKey = useLocaleKey();
  const [vaultMode, setVaultMode] = useState<"vault" | "ledger">("vault");
  const [entries, setEntries] = useState<VaultEntry[]>([]);
  const [sites, setSites] = useState<SiteRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [site, setSite] = useState("");
  const [kind, setKind] = useState<"all" | VaultKind>("all");
  const [statusFilter, setStatusFilter] = useState<"all" | VaultStatus>("all");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [batchBusy, setBatchBusy] = useState(false);
  const [query, setQuery] = useState("");
  const [siteQuery, setSiteQuery] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(8);
  const [form, setForm] = useState<FormState | null>(null);
  const [saving, setSaving] = useState(false);
  const [reviewId, setReviewId] = useState("");
  const [copyingId, setCopyingId] = useState("");
  const [copiedId, setCopiedId] = useState("");
  const [cardCopying, setCardCopying] = useState<{ id: string; field: BankCardCopyField } | null>(null);
  const [cardCopied, setCardCopied] = useState<{ id: string; field: BankCardCopyField } | null>(null);
  const [showCardNumInput, setShowCardNumInput] = useState(false);
  const [highlightId, setHighlightId] = useState("");
  const copiedTimerRef = useRef<number | null>(null);
  const cardCopiedTimerRef = useRef<number | null>(null);
  const highlightTimerRef = useRef<number | null>(null);
  const focusSeqRef = useRef(0);
  const revealSeqRef = useRef(0);
  const loadSeqRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);
  const hasLoadedSitesRef = useRef(false);
  const mountedRef = useRef(true);
  const tableRef = useRef<HTMLTableElement | null>(null);
  const focusedVault = useUi((s) => s.focusedVault);
  const focusedSiteFilter = useUi((s) => s.focusedSiteFilter);
  const secret = useSecretReveal();
  const { confirm, confirmNode } = useConfirm();

  useEffect(() => {
    if (!focusedSiteFilter || focusedSiteFilter.view !== "vault") return;
    const targetSite = focusedSiteFilter.site;
    useUi.getState().clearFocusedSiteFilter();
    setKind("all");
    setStatusFilter("all");
    setQuery("");
    setSite(targetSite);
  }, [focusedSiteFilter]);

  useEffect(() => {
    if (!focusedVault) return;
    const targetId = focusedVault.id;
    useUi.getState().clearFocusedVault();
    const seq = ++focusSeqRef.current;
    setKind("all");
    setStatusFilter("all");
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
    mountedRef.current = true;
    const onHideAll = () => {
      revealSeqRef.current += 1;
    };
    window.addEventListener("jh:hide-secrets", onHideAll);
    return () => {
      mountedRef.current = false;
      revealSeqRef.current += 1;
      loadSeqRef.current += 1;
      loadAbortRef.current?.abort();
      loadAbortRef.current = null;
      window.removeEventListener("jh:hide-secrets", onHideAll);
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
      if (cardCopiedTimerRef.current !== null) window.clearTimeout(cardCopiedTimerRef.current);
      if (highlightTimerRef.current !== null) window.clearTimeout(highlightTimerRef.current);
    };
  }, []);

  const load = useCallback(async (includeSites = true) => {
    const seq = ++loadSeqRef.current;
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (site) params.set("site", site);
      if (kind !== "all") params.set("kind", kind);
      if (statusFilter !== "all") params.set("status", statusFilter);
      if (query.trim()) params.set("q", query.trim());
      const qs = params.toString();
      const shouldFetchSites = includeSites || !hasLoadedSitesRef.current;
      const [entriesData, sitesData] = await Promise.all([
        get<unknown>(`/api/vault/entries${qs ? `?${qs}` : ""}`, controller.signal),
        shouldFetchSites
          ? get<unknown>("/api/vault/sites", controller.signal).catch((err) => {
              if (controller.signal.aborted) throw err;
              return { sites: [] };
            })
          : Promise.resolve(null),
      ]);
      if (!mountedRef.current || seq !== loadSeqRef.current || controller.signal.aborted) return;
      const nextEntries = listOf<VaultEntry>(entriesData, ["entries", "items"]);
      const nextEntryIdSet = new Set(nextEntries.map((e) => e.id));
      setEntries(nextEntries);
      setSelectedIds((prev) => prev.filter((id) => nextEntryIdSet.has(id)));
      if (sitesData !== null) {
        hasLoadedSitesRef.current = true;
        setSites(listOf<SiteRow>(sitesData, ["sites", "items"]));
      }
    } catch (err) {
      if (!mountedRef.current || seq !== loadSeqRef.current || controller.signal.aborted) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      const message = err instanceof ApiError ? err.detail : tr("保险库读取失败");
      setError(message);
    } finally {
      if (mountedRef.current && seq === loadSeqRef.current) {
        if (loadAbortRef.current === controller) loadAbortRef.current = null;
        setLoading(false);
      }
    }
  }, [site, kind, statusFilter, query]);

  useEffect(() => {
    const t = window.setTimeout(() => void load(!hasLoadedSitesRef.current), query ? 220 : 0);
    return () => window.clearTimeout(t);
  }, [load, query]);

  const selectedIdSet = useMemo(() => new Set(selectedIds), [selectedIds]);

  const filteredSites = useMemo(() => {
    const q = siteQuery.trim().toLowerCase();
    if (!q) return sites;
    return sites.filter((s) => s.site.toLowerCase().includes(q));
  }, [sites, siteQuery]);

  const totalCount = useMemo(() => sites.reduce((sum, s) => sum + s.count, 0), [sites]);
  const totalPages = Math.max(1, Math.ceil(entries.length / pageSize));
  const safePage = Math.min(page, totalPages);
  const pagedEntries = useMemo(() => {
    const start = (safePage - 1) * pageSize;
    return entries.slice(start, start + pageSize);
  }, [entries, pageSize, safePage]);

  useEffect(() => {
    setPage(1);
  }, [site, kind, statusFilter, query]);

  useEffect(() => {
    if (page > totalPages) setPage(totalPages);
  }, [page, totalPages]);

  useEffect(() => {
    const pageIds = new Set(pagedEntries.map((entry) => entry.id));
    setSelectedIds((prev) => {
      const next = prev.filter((id) => pageIds.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [pagedEntries]);

  useEffect(() => {
    if (!highlightId || loading) return;
    const index = entries.findIndex((entry) => entry.id === highlightId);
    if (index >= 0) setPage(Math.floor(index / pageSize) + 1);
  }, [entries, highlightId, loading, pageSize]);

  useEffect(() => {
    if (!highlightId || loading) return;
    const row = tableRef.current?.querySelector<HTMLElement>(`[data-vault-row="${highlightId.replace(/"/g, '\\"')}"]`);
    row?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [highlightId, loading, pagedEntries]);

  const reveal = async (entry: VaultEntry) => {
    setReviewId(entry.id);
  };

  const doReveal = async () => {
    const entry = entries.find((e) => e.id === reviewId);
    if (!entry) return;
    setReviewId("");
    const seq = ++revealSeqRef.current;
    try {
      const data = await post<{
        entry?: VaultEntry & { secret?: string; card_secret?: BankCardSecret };
        secret?: string;
        card_secret?: BankCardSecret;
      }>(`/api/vault/entries/${encodeURIComponent(entry.id)}/reveal`, { confirm: true });
      if (!mountedRef.current || seq !== revealSeqRef.current) return;
      if (entry.kind === "bank_card") {
        const cs = data?.card_secret ?? data?.entry?.card_secret;
        if (cs && typeof cs.card_number === "string") {
          secret.show(entry.id, JSON.stringify(cs));
          toast(tr("已显示完整卡号与 CVV，8 秒后自动隐藏"));
        } else {
          toast(tr("银行卡密钥读取失败"), true);
        }
        return;
      }
      const revealed = data?.secret ?? data?.entry?.secret;
      secret.show(entry.id, String(revealed ?? tr("（空）")));
      toast(tr("已显示密钥，8 秒后自动隐藏"));
    } catch (err) {
      if (!mountedRef.current || seq !== revealSeqRef.current) return;
      toast(err instanceof ApiError ? err.detail : tr("密钥读取失败"), true);
    }
  };

  const copyBankCardField = async (entry: VaultEntry, field: BankCardCopyField) => {
    if (cardCopying) return;
    const markCopied = () => {
      if (!mountedRef.current) return;
      setCardCopied({ id: entry.id, field });
      if (cardCopiedTimerRef.current !== null) window.clearTimeout(cardCopiedTimerRef.current);
      cardCopiedTimerRef.current = window.setTimeout(() => {
        cardCopiedTimerRef.current = null;
        if (mountedRef.current) {
          setCardCopied((cur) => (cur?.id === entry.id && cur.field === field ? null : cur));
        }
      }, 1800);
    };
    if (field === "expiry") {
      const exp = entry.card_info?.expiry || parseRevealedCard(secret.shown[entry.id])?.expiry || "";
      if (!exp) return;
      const ok = await copyText(exp);
      if (!ok) {
        toast(tr("复制失败，请检查浏览器剪贴板权限"), true);
        return;
      }
      markCopied();
      toast(tr("已复制有效日期"));
      return;
    }
    setCardCopying({ id: entry.id, field });
    try {
      const alreadyRevealed = parseRevealedCard(secret.shown[entry.id]);
      let ok = false;
      if (alreadyRevealed) {
        const val = field === "cvv" ? alreadyRevealed.cvv : alreadyRevealed.card_number;
        if (!val) throw new Error(field === "cvv" ? tr("该银行卡未保存 CVV") : tr("该银行卡卡号为空"));
        ok = await copyText(val);
      } else {
        ok = await copyAsyncText(async () => {
          const data = await post<{
            secret?: string;
            entry?: { card_secret?: Partial<BankCardSecret> };
          }>(`/api/vault/entries/${encodeURIComponent(entry.id)}/reveal`, {
            confirm: true,
            purpose: "copy",
            field,
          });
          const val = String(
            data?.secret ??
              (field === "cvv" ? data?.entry?.card_secret?.cvv : data?.entry?.card_secret?.card_number) ??
              ""
          );
          if (!val) throw new Error(field === "cvv" ? tr("该银行卡未保存 CVV") : tr("该银行卡卡号为空"));
          return val;
        });
      }
      if (!ok) {
        toast(tr("复制失败，请检查浏览器剪贴板权限"), true);
        return;
      }
      markCopied();
      if (field === "cvv") {
        toast(alreadyRevealed ? tr("已复制 CVV") : tr("已复制 CVV（未显示明文）"));
      } else {
        toast(alreadyRevealed ? tr("已复制卡号") : tr("已复制卡号（未显示明文）"));
      }
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("密钥读取失败"), true);
    } finally {
      setCardCopying(null);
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

  const { hideAll } = secret;
  const lock = useCallback(async () => {
    const ok = await confirm({
      title: tr("立即锁定保险库？"),
      text: tr("锁定后所有已显示的密钥会立刻隐藏，再次查看需重新二次确认。"),
      okText: tr("锁定"),
      tone: "primary",
    });
    if (!ok) return;
    try {
      await post("/api/vault/lock");
      revealSeqRef.current += 1;
      hideAll();
      window.dispatchEvent(new Event("jh:hide-secrets"));
      toast(tr("保险库已锁定"));
    } catch {
      toast(tr("锁定失败，请重试"), true);
    }
  }, [confirm, hideAll]);

  const remove = async (entry: VaultEntry) => {
    const ok = await confirm({
      title: tr("删除这条凭据？"),
      text: tr("{0} · {1} 将被永久删除。", entry.site || tr("未标站点"), entry.label || tr("未命名条目")),
      okText: tr("删除"),
    });
    if (!ok) return;
    try {
      await del(`/api/vault/entries/${encodeURIComponent(entry.id)}`);
      secret.hide(entry.id);
      setSelectedIds((prev) => prev.filter((id) => id !== entry.id));
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("删除失败"), true);
    }
  };

  const batchSetStatus = async (nextStatus: VaultStatus) => {
    if (!selectedIds.length || batchBusy) return;
    setBatchBusy(true);
    const batch = selectedIds.slice(0, 200);
    const rest = selectedIds.slice(200);
    try {
      const res = await post<{ updated?: number }>("/api/vault/entries/batch-status", {
        ids: batch,
        status: nextStatus,
      });
      toast(tr("已更新 {0} 条凭据状态为「{1}」", res?.updated ?? batch.length, STATUS_LABEL[nextStatus] ?? nextStatus));
      setSelectedIds(rest);
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("批量更新失败"), true);
    } finally {
      setBatchBusy(false);
    }
  };

  const batchDelete = async () => {
    if (!selectedIds.length || batchBusy) return;
    const batch = selectedIds.slice(0, 200);
    const rest = selectedIds.slice(200);
    const ok = await confirm({
      title: tr("批量删除 {0} 条凭据？", batch.length),
      text: tr("所选凭据将被永久删除，无法撤销。"),
      okText: tr("批量删除"),
      tone: "danger",
    });
    if (!ok) return;
    setBatchBusy(true);
    try {
      const res = await post<{ deleted?: number }>("/api/vault/entries/batch-delete", { ids: batch });
      for (const id of batch) secret.hide(id);
      toast(tr("已删除 {0} 条凭据", res?.deleted ?? batch.length));
      setSelectedIds(rest);
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("批量删除失败"), true);
    } finally {
      setBatchBusy(false);
    }
  };

  const openEdit = useCallback((entry?: VaultEntry) => {
    setShowCardNumInput(false);
    if (!entry) {
      setForm(emptyForm(site));
      return;
    }
    const nextKind: VaultKind = (VAULT_KINDS as readonly string[]).includes(entry.kind)
      ? (entry.kind as VaultKind)
      : "account";
    setForm({
      id: entry.id,
      originalKind: nextKind,
      site: entry.site || "",
      kind: nextKind,
      label: entry.label || "",
      account: entry.account || "",
      secret: "",
      card_number: "",
      card_expiry: nextKind === "bank_card" ? entry.card_info?.expiry || "" : "",
      card_cvv: "",
      card_masked: nextKind === "bank_card" ? entry.card_info?.masked_number || "" : "",
      note: entry.note || "",
      status: (VAULT_STATUSES as readonly string[]).includes(entry.status)
        ? (entry.status as VaultStatus)
        : "active",
    });
  }, [site]);

  const save = async () => {
    if (!form) return;
    if (!form.site.trim()) return toast(tr("请填写站点"), true);
    if (!form.label.trim()) return toast(tr("请填写条目名称"), true);
    const needsFullCard = !form.id || form.originalKind !== "bank_card";
    const needsNewSecret = !form.id || form.originalKind === "bank_card";
    if (form.kind === "bank_card") {
      if (needsFullCard) {
        if (!form.card_number.trim()) return toast(tr("请填写银行卡号"), true);
        if (!form.card_expiry.trim()) return toast(tr("请填写有效日期（如 08/28）"), true);
        if (!form.card_cvv.trim()) return toast(tr("请填写 CVV 安全码"), true);
      }
    } else if (needsNewSecret && !form.secret.trim()) {
      return toast(form.id ? tr("变更凭据类型需填写新的密钥值") : tr("新增凭据需填写密钥值"), true);
    }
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
      if (form.kind === "bank_card") {
        if (form.card_number.trim()) body.card_number = form.card_number.trim();
        if (form.card_expiry.trim()) body.card_expiry = form.card_expiry.trim();
        if (form.card_cvv.trim()) body.card_cvv = form.card_cvv.trim();
      } else if (form.secret.trim()) {
        body.secret = form.secret;
      }
      if (form.id) {
        await patch(`/api/vault/entries/${encodeURIComponent(form.id)}`, body);
        secret.hide(form.id);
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

  const topbarActions = useMemo(
    () => (
      <>
        <Segment
          value={vaultMode}
          onChange={(v) => setVaultMode(v)}
          options={[
            { value: "vault" as const, label: bilingual("凭据保险库", "Vault") },
            { value: "ledger" as const, label: bilingual("账号资产台账", "Asset Ledger") },
          ]}
        />
        <Button size="sm" onClick={() => void lock()}>
          <Lock size={13} strokeWidth={1.7} />
          {tr("立即锁定")}
        </Button>
        <Button size="sm" variant="primary" onClick={() => { setVaultMode("vault"); openEdit(); }}>
          <Plus size={13} strokeWidth={1.7} />
          {tr("新增凭据")}
        </Button>
      </>
    ),
    [lock, openEdit, localeKey, vaultMode]
  );
  const topbarSlot = useMemo(() => ({ actions: topbarActions }), [topbarActions]);
  useTopbarSlot(topbarSlot);

  if (vaultMode === "ledger") {
    return (
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--jh-canvas)]">
        <Suspense fallback={<div className="grid flex-1 place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
          <AssetLedgerView
            initialSite={site}
            onOpenRun={(rid) => {
              useUi.getState().openRun(rid);
            }}
          />
        </Suspense>
      </div>
    );
  }

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[228px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[auto_minmax(min-content,1fr)] max-[980px]:overflow-y-auto">
      <aside className="flex min-h-0 flex-col gap-2 border-r border-line bg-[var(--jh-sidebar)] p-2.5 max-[980px]:overflow-visible max-[980px]:border-r-0 max-[980px]:border-b" aria-label={tr("站点筛选")}>
        <label className="flex min-h-[28px] max-sm:h-9 w-full flex-none items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
          <Search size={13} strokeWidth={1.7} className="shrink-0" />
          <input
            className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
            placeholder={tr("搜索站点")}
            value={siteQuery}
            onChange={(e) => setSiteQuery(e.target.value)}
            aria-label={tr("搜索站点")}
          />
        </label>
        <div className="flex min-h-0 flex-1 flex-col gap-1 overflow-y-auto max-[980px]:flex-none max-[980px]:flex-row max-[980px]:items-center max-[980px]:overflow-x-auto max-[980px]:overflow-y-visible max-[980px]:pb-0.5">
          <button
            type="button"
            onClick={() => setSite("")}
            className={`flex w-full flex-none items-center justify-between gap-2 rounded-[8px] border px-2.5 py-2 text-left transition-colors max-[980px]:w-auto ${
              site
                ? "border-transparent text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
                : "border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] text-tx shadow-[var(--jh-sheen)]"
            }`}
          >
            <span className="truncate text-[11.5px] font-medium">{tr("全部站点")}</span>
            <span className="shrink-0 font-mono text-[10px] tabular-nums text-tx3">{totalCount}</span>
          </button>
          {filteredSites.map((s) => (
            <button
              key={s.site}
              type="button"
              onClick={() => setSite(s.site === site ? "" : s.site)}
              className={`flex w-full flex-none items-center gap-2 rounded-[8px] border px-2 py-1.5 text-left transition-colors max-[980px]:w-auto ${
                site === s.site
                  ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-tx"
                  : "border-transparent text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
              }`}
              title={`${s.site || tr("未标站点")} · ${tr("{0} 条", s.count)} · ${fmtDay(s.last_updated)}`}
            >
              <span className="grid h-[20px] w-[20px] flex-none place-items-center rounded-[5px] border border-[var(--jh-line)] bg-[var(--jh-elevated)] font-mono text-[9px] font-semibold uppercase text-tx2">
                {siteInitial(s.site)}
              </span>
              <span className="min-w-0 flex-1 truncate font-mono text-[11px]">{s.site || tr("未标站点")}</span>
              <span className="shrink-0 font-mono text-[10px] tabular-nums text-tx3">{s.count}</span>
            </button>
          ))}
          {!filteredSites.length && !loading && (
            <p className="px-2 py-1 text-[10px] text-tx3">{sites.length ? tr("没有匹配的站点") : tr("尚无站点记录")}</p>
          )}
        </div>
        <div className="mt-auto flex flex-none items-center border-t border-[var(--jh-line)] px-1 pt-2.5 max-[980px]:hidden">
          <span
            title={tr("0600 加密 · 审计留痕")}
            className="inline-flex max-w-full items-center gap-1 overflow-hidden whitespace-nowrap rounded-md border border-teal/30 bg-teal/10 px-2 py-1 text-[10px] font-medium text-teal"
          >
            <ShieldCheck size={11} strokeWidth={1.8} className="shrink-0" />
            <span className="truncate">{tr("0600 加密 · 审计留痕")}</span>
          </span>
        </div>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-col gap-3 p-4 max-[980px]:min-h-fit max-[720px]:p-3">
        <div className="flex flex-none flex-wrap items-center gap-2">
          <Segment
            value={kind}
            onChange={(v) => setKind(v)}
            options={[{ value: "all" as const, label: tr("全部") }, ...VAULT_KINDS.map((k) => ({ value: k, label: KIND_LABEL[k] }))]}
          />
          <Select
            value={statusFilter}
            onChange={(v) => setStatusFilter(v as "all" | VaultStatus)}
            ariaLabel={tr("状态筛选")}
            size="sm"
            className="w-[108px]"
            options={[
              { value: "all", label: tr("全部状态") },
              ...VAULT_STATUSES.map((st) => ({ value: st, label: STATUS_LABEL[st] ?? st })),
            ]}
          />
          {site && (
            <>
              <Button size="sm" onClick={() => useUi.getState().openSiteIn("docs", site)}>
                <FileText size={12} strokeWidth={1.7} />
                {tr("同站文档")}
              </Button>
              <Button
                size="sm"
                onClick={() => useUi.getState().startNewRunWithDraft(tr("请基于站点「{0}」保险库中的凭据继续处理：", site))}
              >
                <MessageSquarePlus size={12} strokeWidth={1.7} />
                {tr("引用到新对话")}
              </Button>
            </>
          )}
          <span className="flex-1" />
          <label className="flex min-h-[28px] max-sm:h-9 w-full sm:w-[190px] items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
            <Search size={13} strokeWidth={1.7} className="shrink-0" />
            <input
              className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
              placeholder={tr("搜索标签 / 账号")}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label={tr("搜索凭据")}
            />
          </label>
          <IconButton label={tr("刷新")} onClick={() => void load(true)}>
            <RefreshCw size={14} strokeWidth={1.7} />
          </IconButton>
        </div>

        {selectedIds.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 rounded-lg border border-accent/35 bg-accent/8 px-3 py-1.5 text-[11px]">
            <span className="font-medium text-tx">{tr("已选 {0} 条凭据", selectedIds.length)}</span>
            <Button size="sm" disabled={batchBusy} onClick={() => void batchSetStatus("active")}>
              {tr("标记有效")}
            </Button>
            <Button size="sm" disabled={batchBusy} onClick={() => void batchSetStatus("review")}>
              {tr("标记待复核")}
            </Button>
            <Button size="sm" disabled={batchBusy} onClick={() => void batchSetStatus("expired")}>
              {tr("标记已失效")}
            </Button>
            <Button size="sm" variant="danger" disabled={batchBusy} onClick={() => void batchDelete()}>
              <Trash2 size={11} strokeWidth={1.7} />
              {tr("批量删除")}
            </Button>
            <button
              type="button"
              onClick={() => setSelectedIds([])}
              className="ml-auto text-[10.5px] text-tx3 hover:text-tx"
            >
              {tr("取消选择")}
            </button>
          </div>
        )}

        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
            {error}
            <button type="button" className="ml-2 underline" onClick={() => void load(true)}>
              {tr("重试")}
            </button>
          </div>
        )}

        <p className="text-[10px] text-tx3 min-[720px]:hidden">{tr("左右滑动查看凭据详情和操作")}</p>
        <div className="jh-surface flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[11px] max-[980px]:flex-none max-[980px]:min-h-[280px]">
          <div className="min-h-0 flex-1 overflow-auto [contain:paint]">
          <table ref={tableRef} className="w-full table-fixed border-collapse text-left" style={{ minWidth: 880 }}>
            <colgroup>
              <col style={{ width: 34 }} />
              <col style={{ width: "24%" }} />
              <col style={{ width: 88 }} />
              <col style={{ width: "14%" }} />
              <col style={{ width: 256 }} />
              <col style={{ width: 74 }} />
              <col style={{ width: 92 }} />
            </colgroup>
            <thead>
              <tr className="h-9 whitespace-nowrap bg-[var(--jh-sidebar)] text-[10px] font-semibold tracking-[.04em] text-tx3">
                <th className="px-2">
                  <Checkbox
                    checked={pagedEntries.length > 0 && pagedEntries.every((e) => selectedIdSet.has(e.id))}
                    onChange={(checked) =>
                      setSelectedIds((prev) => {
                        const pageIds = pagedEntries.map((e) => e.id);
                        if (checked) return Array.from(new Set([...prev, ...pageIds]));
                        const pageIdSet = new Set(pageIds);
                        return prev.filter((id) => !pageIdSet.has(id));
                      })
                    }
                    label={tr("全选当前页")}
                  />
                </th>
                <th className="px-2.5 font-semibold">{tr("站点 / 凭据")}</th>
                <th className="px-2.5 font-semibold">{tr("类型")}</th>
                <th className="px-2.5 font-semibold">{tr("账号标识")}</th>
                <th className="px-2.5 font-semibold">{tr("密钥值")}</th>
                <th className="px-2.5 font-semibold">{tr("状态")}</th>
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
                      icon={Lock}
                      title={site || kind !== "all" || statusFilter !== "all" || query ? tr("没有符合条件的凭据") : tr("保险库还是空的")}
                      desc={site || kind !== "all" || statusFilter !== "all" || query ? tr("可清除筛选后重试。") : tr("点击右上角「新增凭据」添加第一条记录。")}
                    />
                  </td>
                </tr>
              )}
              {!loading &&
                pagedEntries.map((entry) => (
                  <tr
                    key={entry.id}
                    data-vault-row={entry.id}
                    className={
                      highlightId === entry.id
                        ? "border-t border-line align-middle bg-amber/10 ring-1 ring-inset ring-amber/35 transition-colors"
                        : "border-t border-line align-middle transition-colors hover:bg-accent/5"
                    }
                  >
                    <td className="px-2">
                      <Checkbox
                        checked={selectedIdSet.has(entry.id)}
                        onChange={(checked) =>
                          setSelectedIds((prev) =>
                            checked ? (prev.includes(entry.id) ? prev : [...prev, entry.id]) : prev.filter((id) => id !== entry.id)
                          )
                        }
                        label={tr("选择 {0}", entry.label || entry.id)}
                      />
                    </td>
                    <td className="h-[46px] px-2.5">
                      <span className="flex items-center gap-1.5 min-w-0">
                        <span className="truncate text-[11.5px] text-tx" title={entry.label || tr("未命名条目")}>
                          {entry.label || tr("未命名条目")}
                        </span>
                        {entry.kind === "bank_card" && entry.card_info?.brand && (
                          <span className="shrink-0 rounded border border-line bg-elev px-1 py-px font-mono text-[9px] text-tx2">
                            {entry.card_info.brand}
                          </span>
                        )}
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
                          seedExpiresAt={secret.expiresAt[entry.id]}
                          onRevealSeed={() => reveal(entry)}
                          onHideSeed={() => secret.hide(entry.id)}
                        />
                      ) : entry.kind === "bank_card" ? (
                        <BankCardCell
                          cardInfo={entry.card_info}
                          revealed={parseRevealedCard(secret.shown[entry.id])}
                          expiresAt={secret.expiresAt[entry.id]}
                          label={entry.label || tr("银行卡")}
                          onReveal={() => reveal(entry)}
                          onHide={() => secret.hide(entry.id)}
                          onCopyField={(field) => void copyBankCardField(entry, field)}
                          copiedField={cardCopied?.id === entry.id ? cardCopied.field : ""}
                          copyingField={cardCopying?.id === entry.id ? cardCopying.field : ""}
                        />
                      ) : (
                        <SecretCell
                          value={secret.shown[entry.id]}
                          expiresAt={secret.expiresAt[entry.id]}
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
                      <Pill tone={STATUS_TONE[entry.status] ?? "idle"}>
                        <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-current" />
                        {STATUS_LABEL[entry.status] ?? entry.status}
                      </Pill>
                    </td>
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
          </div>
          <div className="flex min-h-8 flex-wrap items-center gap-2 border-t border-[var(--jh-line)] px-2.5 py-1.5 text-[9.5px] text-tx3">
            <span>{tr("密钥值从不写入会话记录")}</span>
            {Object.keys(secret.shown).length > 0 && (
              <span className="ml-auto inline-flex items-center gap-1 whitespace-nowrap text-amber">
                <Eye size={12} strokeWidth={1.7} />
                {tr("有 {0} 条正在显示明文", Object.keys(secret.shown).length)}
              </span>
            )}
          </div>
          <PaginationBar
            page={safePage}
            pageSize={pageSize}
            total={entries.length}
            pageSizeOptions={[8, 12, 20, 50]}
            onPageChange={setPage}
            onPageSizeChange={setPageSize}
          />
        </div>

        {reviewId && (() => {
          const reviewEntry = entries.find((e) => e.id === reviewId);
          const isCard = reviewEntry?.kind === "bank_card";
          return (
            <Dialog
              open
              onClose={() => setReviewId("")}
              title={isCard ? tr("显示这张银行卡的完整卡号与 CVV？") : tr("显示这份凭据的密钥值？")}
              description={
                isCard
                  ? tr("完整卡号与 CVV 将显示 8 秒并自动隐藏，本次操作会写入审计日志。请确认当前环境无旁观者或录屏。")
                  : tr("明文会显示 8 秒并自动隐藏，本次操作会写入审计日志。请确认当前环境无旁观者或录屏。")
              }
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
          );
        })()}

        <Dialog
          open={Boolean(form)}
          onClose={() => (saving ? undefined : setForm(null))}
          width={480}
          title={form?.id ? tr("编辑保险库凭据") : tr("新增保险库凭据")}
          description={
            form?.kind === "bank_card"
              ? form?.id && form.originalKind === "bank_card"
                ? tr("卡号与 CVV 留空表示不修改，有效日期可直接修改；填写新值将覆盖原密文。")
                : tr("卡号与 CVV 仅以密文保存；列表仅展示脱敏卡号与明文有效日期，CVV 默认隐藏。")
              : form?.id && form.originalKind !== "bank_card"
                ? tr("密钥值留空表示不修改；填写后将覆盖原密文。")
                : tr("原文仅以密文保存，不会进入聊天记录或文档。")
          }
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
            <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("站点")}</span>
                <Input
                  value={form.site}
                  onChange={(e) => setForm({ ...form, site: e.target.value })}
                  placeholder={form.kind === "bank_card" ? tr("发卡行或适用站点（如 stripe.com / 招商银行）") : "example.com"}
                />
              </label>
              <div className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("类型")}</span>
                <Select
                  value={form.kind}
                  onChange={(v) => {
                    setShowCardNumInput(false);
                    setForm({ ...form, kind: v as VaultKind });
                  }}
                  ariaLabel={tr("类型")}
                  options={VAULT_KINDS.map((k) => ({ value: k, label: KIND_LABEL[k] }))}
                />
              </div>
              <div className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("状态")}</span>
                <Select
                  value={form.status}
                  onChange={(v) => setForm({ ...form, status: v as VaultStatus })}
                  ariaLabel={tr("状态")}
                  options={VAULT_STATUSES.map((s) => ({ value: s, label: STATUS_LABEL[s] }))}
                />
              </div>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("条目名称")}</span>
                <Input
                  value={form.label}
                  onChange={(e) => setForm({ ...form, label: e.target.value })}
                  placeholder={form.kind === "bank_card" ? tr("Visa 美元主卡 / 订阅虚拟卡") : tr("主账号 / 控制台访问")}
                />
              </label>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">
                  {form.kind === "bank_card" ? tr("持卡人姓名（可选）") : tr("账号标识")}
                </span>
                <Input
                  value={form.account}
                  onChange={(e) => setForm({ ...form, account: e.target.value })}
                  placeholder={
                    form.kind === "bank_card"
                      ? tr("如 ZHANG SAN（不含卡号或 CVV）")
                      : tr("邮箱、用户名或 Key 名称（不含密钥）")
                  }
                />
              </label>
              {form.kind === "bank_card" ? (
                <>
                  <label className="flex flex-col gap-1 sm:col-span-2">
                    <span className="flex items-center gap-1 text-[10px] text-tx3">
                      <CreditCard size={11} strokeWidth={1.7} />
                      {tr("银行卡号（保存后脱敏显示）")}
                    </span>
                    <div className="relative flex items-center">
                      <Input
                        type={showCardNumInput ? "text" : "password"}
                        inputMode="numeric"
                        autoComplete="new-password"
                        value={form.card_number}
                        onChange={(e) => setForm({ ...form, card_number: e.target.value })}
                        placeholder={
                          form.id && form.originalKind === "bank_card"
                            ? form.card_masked
                              ? tr("{0}（留空表示不修改）", form.card_masked)
                              : tr("留空表示不修改")
                            : tr("12–19 位银行卡号")
                        }
                        className="pr-8 font-mono"
                      />
                      <button
                        type="button"
                        aria-label={showCardNumInput ? tr("隐藏卡号输入") : tr("显示卡号输入")}
                        onClick={() => setShowCardNumInput((v) => !v)}
                        className="absolute right-1.5 grid h-6 w-6 place-items-center rounded text-tx3 hover:text-tx"
                      >
                        {showCardNumInput ? <EyeOff size={13} strokeWidth={1.7} /> : <Eye size={13} strokeWidth={1.7} />}
                      </button>
                    </div>
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-tx3">{tr("有效日期（明文展示）")}</span>
                    <Input
                      type="text"
                      inputMode="numeric"
                      autoComplete="off"
                      maxLength={12}
                      value={form.card_expiry}
                      onChange={(e) =>
                        setForm({ ...form, card_expiry: formatExpiryInput(e.target.value, form.card_expiry) })
                      }
                      placeholder={tr("MM/YY（如 08/28）")}
                      className="font-mono"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-tx3">{tr("CVV 安全码（保存后隐藏）")}</span>
                    <Input
                      type="password"
                      inputMode="numeric"
                      autoComplete="new-password"
                      maxLength={4}
                      value={form.card_cvv}
                      onChange={(e) => setForm({ ...form, card_cvv: e.target.value.replace(/\D/g, "").slice(0, 4) })}
                      placeholder={form.id && form.originalKind === "bank_card" ? tr("留空表示不修改") : tr("3–4 位数字")}
                      className="font-mono"
                    />
                  </label>
                </>
              ) : (
                <label className="flex flex-col gap-1 sm:col-span-2">
                  <span className="text-[10px] text-tx3">
                    {form.kind === "totp" ? tr("TOTP 密钥 / otpauth:// 链接") : tr("密钥值")}
                  </span>
                  <Input
                    type="password"
                    autoComplete="new-password"
                    value={form.secret}
                    onChange={(e) => setForm({ ...form, secret: e.target.value })}
                    placeholder={
                      form.id && form.originalKind !== "bank_card"
                        ? tr("留空表示不修改")
                        : form.kind === "totp"
                          ? tr("粘贴 Base32 密钥或 otpauth://totp/... 链接")
                          : tr("密码 / API Key / Token")
                    }
                  />
                </label>
              )}
              <label className="flex flex-col gap-1 sm:col-span-2">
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

import { tr } from "@/i18n";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AppWindow,
  Check,
  Copy,
  ExternalLink,
  FileUp,
  Globe,
  Inbox,
  KeyRound,
  Link2,
  Pencil,
  PlugZap,
  Plus,
  RefreshCw,
  Server,
  Settings2,
  Tag,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import {
  Button,
  Checkbox,
  EmptyState,
  IconButton,
  Input,
  Panel,
  Pill,
  Segment,
  Select,
  Switch,
  Textarea,
} from "@/components/ui/primitives";
import { PaginationBar } from "@/components/ui/PaginationBar";
import { useTopbarSlot } from "@/shell/topbarSlot";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { copyText, fmtBytes, fmtDay, fmtRelative, fmtTime } from "@/lib/format";
import {
  buildImportFileState,
  buildImportRequestPayload,
  canSubmitMailImport,
  formatInvalidLineList,
  hasPartialImportFailure,
  inspectImportFile,
  MAX_MAIL_IMPORT_FILE_BYTES,
  resolveClearImportFile,
  resolveImportTextChange,
  type ImportFileState,
} from "./mailImportState";
import {
  batchDeleteAccounts,
  createDomainAddress,
  createPrimeAlias,
  deleteAccount,
  deleteDomainProvider,
  deleteMaster,
  fetchMessages,
  importAccounts,
  loadAccounts,
  loadDomainProviders,
  loadMasters,
  loadPrimeAccounts,
  loadPrimeSettings,
  saveDomainProvider,
  saveMaster,
  savePrimeSettings,
  syncDomainAddresses,
  syncPrime,
  testDomainProvider,
  type AccountsPayload,
  type DomainMailProvider,
  type DomainProviderTestResult,
  type ICloudMaster,
  type MailAccountRow,
  type MailImportResponse,
  type MailMessage,
  type MailTag,
  type PrimeAccount,
  type PrimeServiceSettings,
} from "./mailApi";
import {
  AccountTagsDialog,
  BatchTagsDialog,
  SiteUsageDialog,
  TagChip,
  TagFilterBar,
  TagManagerDialog,
  UsageSummaryCell,
} from "./MailTagsAndUsage";

type MailTab = "accounts" | "domain" | "icloud";
type SourceFilter = "all" | "microsoft" | "icloud" | "domain";
type StatusFilter = "all" | "ready" | "invalid" | "missing_token";

const PAGE = 60;
const ICLOUD_PRIME_REPO_URL = "https://github.com/JamesZhaoY/icloud-prime";

function safeHttpUrl(raw: string): string {
  const s = (raw || "").trim();
  if (!s || /[\x00-\x20\x7f]/.test(s)) return "";
  try {
    const parsed = new URL(s);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    if (parsed.username || parsed.password || parsed.search || parsed.hash) return "";
    return parsed.toString().replace(/\/+$/, "");
  } catch {
    return "";
  }
}

interface DomainFormState {
  id: string;
  originalBaseUrl: string;
  probedForUrl: string;
  name: string;
  base_url: string;
  admin_password: string;
  clear_admin_password: boolean;
  has_saved_admin_password: boolean;
  masked_admin_password: string;
  admin_password_state: "configured" | "missing" | "undecryptable";
  site_password: string;
  clear_site_password: boolean;
  has_saved_site_password: boolean;
  masked_site_password: string;
  site_password_state: "configured" | "missing" | "undecryptable";
  default_domain: string;
  domains: string[];
  random_subdomain_domains: string[];
  enable_prefix: boolean;
  enable_random_subdomain: boolean;
  name_prefix: string;
  name_length: string;
  auto_create_on_lease: boolean;
  enabled: boolean;
  disable_admin_password_check: boolean;
  server_version: string;
}

const EMPTY_DOMAIN_FORM: DomainFormState = {
  id: "",
  originalBaseUrl: "",
  probedForUrl: "",
  name: "",
  base_url: "",
  admin_password: "",
  clear_admin_password: false,
  has_saved_admin_password: false,
  masked_admin_password: "",
  admin_password_state: "missing",
  site_password: "",
  clear_site_password: false,
  has_saved_site_password: false,
  masked_site_password: "",
  site_password_state: "missing",
  default_domain: "",
  domains: [],
  random_subdomain_domains: [],
  enable_prefix: true,
  enable_random_subdomain: false,
  name_prefix: "",
  name_length: "10",
  auto_create_on_lease: true,
  enabled: true,
  disable_admin_password_check: false,
  server_version: "",
};

function normalizeUiBaseUrl(raw: string): string {
  return raw
    .trim()
    .replace(/\/+$/, "")
    .replace(
      /\/(?:open_api\/settings|admin\/new_address|admin\/address|admin\/mails|api\/new_address|api\/mails|health_check|admin)$/i,
      ""
    )
    .replace(/\/+$/, "")
    .toLowerCase();
}

function providerToForm(p: DomainMailProvider): DomainFormState {
  return {
    id: p.id,
    originalBaseUrl: p.base_url,
    probedForUrl: normalizeUiBaseUrl(p.base_url),
    name: p.name,
    base_url: p.base_url,
    admin_password: "",
    clear_admin_password: false,
    has_saved_admin_password: p.has_admin_password,
    masked_admin_password: p.masked_admin_password,
    admin_password_state: p.admin_password_state,
    site_password: "",
    clear_site_password: false,
    has_saved_site_password: p.has_site_password,
    masked_site_password: p.masked_site_password,
    site_password_state: p.site_password_state,
    default_domain: p.default_domain,
    domains: [...p.domains],
    random_subdomain_domains: [...p.random_subdomain_domains],
    enable_prefix: p.enable_prefix,
    enable_random_subdomain: p.enable_random_subdomain,
    name_prefix: p.name_prefix,
    name_length: String(p.name_length || 10),
    auto_create_on_lease: p.auto_create_on_lease,
    enabled: p.enabled,
    disable_admin_password_check: p.disable_admin_password_check,
    server_version: p.server_version,
  };
}

function statusTone(row: MailAccountRow): { tone: "ok" | "warn" | "err"; text: string } {
  const boss = String(row.status ?? "").toLowerCase();
  if (boss === "error" || boss === "failed" || boss === "invalid") return { tone: "err", text: tr("失效") };
  if (boss === "pending" || boss === "review") return { tone: "warn", text: tr("待检查") };
  if (!row.has_token) return { tone: "warn", text: tr("缺少凭据") };
  return { tone: "ok", text: tr("就绪") };
}

function kindLabel(row: MailAccountRow): string {
  const k = String(row.kind || "").toLowerCase();
  if (k === "cf_temp_email") return tr("域名邮箱");
  if (k === "cf_temp_email_jwt") return tr("域名 JWT");
  return row.kind || row.source || "—";
}

function providerStatus(p: DomainMailProvider): { tone: "ok" | "warn" | "err" | "idle"; text: string } {
  if (p.admin_password_state === "undecryptable" || p.site_password_state === "undecryptable") {
    return { tone: "err", text: tr("密文异常") };
  }
  if (p.last_error) return { tone: "err", text: tr("连接异常") };
  if (!p.enabled) return { tone: "idle", text: tr("已停用") };
  if (!p.has_admin_password && !p.disable_admin_password_check) {
    return { tone: "warn", text: tr("缺少管理密码") };
  }
  if (p.domains.length > 0) {
    return {
      tone: "ok",
      text: p.server_version ? tr("已连接 · {0}", p.server_version) : tr("已就绪"),
    };
  }
  return { tone: "warn", text: tr("待测试") };
}

function MessageCard({ msg }: { msg: MailMessage }) {
  return (
    <article className="rounded-md border border-line bg-panel2 px-2.5 py-2">
      <header className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-[11.5px] font-medium text-tx" title={msg.subject}>
            {msg.subject || tr("（无主题）")}
          </div>
          <div className="mt-0.5 truncate font-mono text-[9.5px] text-tx3">
            {msg.from || tr("未知发件人")} · {msg.folder} · {fmtDay(msg.received_epoch)} {fmtTime(msg.received_epoch)}
          </div>
        </div>
        {msg.primary_code ? (
          <Pill tone="ok">
            <KeyRound size={10} strokeWidth={1.7} />
            {msg.primary_code}
          </Pill>
        ) : (
          <Pill tone="idle">{tr("无验证码")}</Pill>
        )}
      </header>
      {(msg.sanitized_body || msg.sanitized_preview) && (
        <p className="mt-1.5 line-clamp-3 text-[10.5px] leading-relaxed text-tx2">
          {msg.sanitized_body || msg.sanitized_preview}
        </p>
      )}
      {!!msg.verification_links.length && (
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {msg.verification_links.slice(0, 3).map((link) => (
            <a
              key={link}
              href={link}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex max-w-full items-center gap-1 truncate rounded border border-line px-1.5 py-0.5 font-mono text-[9.5px] text-accent hover:bg-accent/10"
            >
              <Link2 size={10} strokeWidth={1.7} />
              <span className="truncate">{link.replace(/^https?:\/\//, "").slice(0, 60)}</span>
            </a>
          ))}
        </div>
      )}
    </article>
  );
}

export function MailView() {
  const localeKey = useLocaleKey();
  const [tab, setTab] = useState<MailTab>("accounts");
  const [source, setSource] = useState<SourceFilter>("all");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [batchDeleting, setBatchDeleting] = useState(false);
  const [search, setSearch] = useState("");
  const [payload, setPayload] = useState<AccountsPayload | null>(null);
  const [masters, setMasters] = useState<ICloudMaster[]>([]);
  const [domainProviders, setDomainProviders] = useState<DomainMailProvider[]>([]);
  const [prime, setPrime] = useState<PrimeAccount[]>([]);
  const [primeSettings, setPrimeSettings] = useState<PrimeServiceSettings>({
    icloud_prime_url: "http://127.0.0.1:8081",
    has_icloud_prime_token: false,
    icloud_prime_token_unreadable: false,
    icloud_prime_token_mismatch: false,
    masked_icloud_prime_token: "",
  });
  const [primeLoading, setPrimeLoading] = useState(false);
  const [primeError, setPrimeError] = useState("");
  const [primeLoadedOnce, setPrimeLoadedOnce] = useState(false);
  const [primeEmbedOpen, setPrimeEmbedOpen] = useState(false);
  const [primeFrameKey, setPrimeFrameKey] = useState(0);
  const [primeConfigOpen, setPrimeConfigOpen] = useState(false);
  const [primeConfigSaving, setPrimeConfigSaving] = useState(false);
  const [primeConfigForm, setPrimeConfigForm] = useState({
    url: "http://127.0.0.1:8081",
    token: "",
    clear_token: false,
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);
  const [copiedEmail, setCopiedEmail] = useState("");

  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [importKind, setImportKind] = useState("auto");
  const [importMaster, setImportMaster] = useState("");
  const [importing, setImporting] = useState(false);
  const [importReading, setImportReading] = useState(false);
  const [importDragOver, setImportDragOver] = useState(false);
  const [importFileState, setImportFileState] = useState<ImportFileState | null>(null);
  const [importFeedback, setImportFeedback] = useState<MailImportResponse | null>(null);
  const importFileRef = useRef<HTMLInputElement>(null);
  const importReadSeqRef = useRef(0);

  const [masterOpen, setMasterOpen] = useState(false);
  const [masterForm, setMasterForm] = useState({ email: "", app_password: "", imap_host: "imap.mail.me.com", imap_port: 993 });

  const [domainModalOpen, setDomainModalOpen] = useState(false);
  const [domainForm, setDomainForm] = useState<DomainFormState>(EMPTY_DOMAIN_FORM);
  const [domainSaving, setDomainSaving] = useState(false);
  const [domainTesting, setDomainTesting] = useState(false);
  const [domainTestResult, setDomainTestResult] = useState<DomainProviderTestResult | null>(null);
  const [domainTestError, setDomainTestError] = useState("");
  const [busyProviderId, setBusyProviderId] = useState("");

  const [createAddrProvider, setCreateAddrProvider] = useState<DomainMailProvider | null>(null);
  const [createAddrForm, setCreateAddrForm] = useState({
    name: "",
    domain: "",
    label: "",
    enable_random_subdomain: false,
  });
  const [creatingAddr, setCreatingAddr] = useState(false);
  const [lastCreatedEmail, setLastCreatedEmail] = useState("");

  const [deleteTarget, setDeleteTarget] = useState<MailAccountRow | null>(null);
  const [deleteRemoteChecked, setDeleteRemoteChecked] = useState(false);
  const [deletingAccount, setDeletingAccount] = useState(false);

  const [filterTagIds, setFilterTagIds] = useState<string[]>([]);
  const [selectedEmails, setSelectedEmails] = useState<string[]>([]);
  const [tagManagerOpen, setTagManagerOpen] = useState(false);
  const [editingTagsAccount, setEditingTagsAccount] = useState<MailAccountRow | null>(null);
  const [batchTagsMode, setBatchTagsMode] = useState<"add" | "remove" | null>(null);
  const [usageDetailEmail, setUsageDetailEmail] = useState("");

  const [pickEmail, setPickEmail] = useState("");
  const [messages, setMessages] = useState<MailMessage[]>([]);
  const [pickBusy, setPickBusy] = useState(false);
  const [pickError, setPickError] = useState("");
  const pickupRequest = useRef(0);
  const loadSeqRef = useRef(0);
  const hasLoadedStaticRef = useRef(false);
  const domainTestSeqRef = useRef(0);
  const primeSeqRef = useRef(0);
  const closePickup = useCallback(() => {
    pickupRequest.current += 1;
    setPickEmail("");
    setMessages([]);
  }, []);
  const { confirm, confirmNode } = useConfirm();

  const load = useCallback(async (includeStatic = true) => {
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setError("");
    const shouldFetchStatic = includeStatic || !hasLoadedStaticRef.current;
    try {
      const [accounts, masterList, providerList] = await Promise.all([
        loadAccounts({
          search,
          source: source === "all" ? "" : source,
          status: statusFilter === "all" ? "" : statusFilter,
          tagIds: filterTagIds.length > 0 ? filterTagIds : undefined,
          limit: PAGE,
          offset,
        }),
        shouldFetchStatic ? loadMasters().catch(() => [] as ICloudMaster[]) : Promise.resolve(null),
        shouldFetchStatic ? loadDomainProviders().catch(() => [] as DomainMailProvider[]) : Promise.resolve(null),
      ]);
      if (seq !== loadSeqRef.current) return;
      if (offset > 0 && offset >= accounts.total) {
        setOffset(Math.max(0, Math.ceil(accounts.total / PAGE) - 1) * PAGE);
        return;
      }
      setPayload(accounts);
      if (masterList !== null) setMasters(masterList);
      if (providerList !== null) setDomainProviders(providerList);
      if (shouldFetchStatic) hasLoadedStaticRef.current = true;
      const visibleEmailSet = new Set(accounts.accounts.map((r) => r.email));
      setSelectedEmails((prev) => prev.filter((em) => visibleEmailSet.has(em)));
    } catch (err) {
      if (seq === loadSeqRef.current) {
        setError(err instanceof Error ? err.message : tr("邮箱账号读取失败"));
      }
    } finally {
      if (seq === loadSeqRef.current) {
        setLoading(false);
      }
    }
  }, [search, source, statusFilter, filterTagIds, offset]);
  const loadRef = useRef(load);
  loadRef.current = load;

  useEffect(() => {
    const timer = window.setTimeout(() => void load(!hasLoadedStaticRef.current), 200);
    return () => window.clearTimeout(timer);
  }, [load]);

  const selectedEmailSet = useMemo(() => new Set(selectedEmails), [selectedEmails]);

  const refreshPrime = useCallback(async (showErrorToast = false) => {
    const seq = ++primeSeqRef.current;
    setPrimeLoading(true);
    setPrimeError("");
    try {
      const [stRes, accRes] = await Promise.allSettled([
        loadPrimeSettings(),
        loadPrimeAccounts(),
      ]);
      if (seq !== primeSeqRef.current) return;
      if (stRes.status === "fulfilled") setPrimeSettings(stRes.value);
      if (accRes.status === "fulfilled") {
        setPrime(accRes.value);
        setPrimeError("");
        setPrimeLoadedOnce(true);
      } else {
        const err = accRes.reason;
        const msg = err instanceof Error ? err.message : tr("iCloud Prime 读取失败");
        setPrime([]);
        setPrimeError(msg);
        setPrimeLoadedOnce(true);
        if (showErrorToast) toast(msg, true);
      }
    } finally {
      if (seq === primeSeqRef.current) setPrimeLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab !== "icloud" || primeLoadedOnce) return;
    void refreshPrime(false);
  }, [tab, primeLoadedOnce, refreshPrime]);

  const rows = payload?.accounts ?? [];
  const counts = payload?.counts ?? { total: 0, microsoft: 0, icloud: 0, domain: 0 };
  const domainCount = counts.domain ?? 0;
  const total = payload?.total ?? 0;

  const openNewDomainProvider = useCallback(() => {
    domainTestSeqRef.current += 1;
    setDomainTesting(false);
    setDomainForm({ ...EMPTY_DOMAIN_FORM });
    setDomainTestResult(null);
    setDomainTestError("");
    setDomainModalOpen(true);
  }, []);

  function openEditDomainProvider(p: DomainMailProvider) {
    domainTestSeqRef.current += 1;
    setDomainTesting(false);
    setDomainForm(providerToForm(p));
    setDomainTestResult(null);
    setDomainTestError("");
    setDomainModalOpen(true);
  }

  function closeDomainModal() {
    if (domainSaving) return;
    domainTestSeqRef.current += 1;
    setDomainTesting(false);
    setDomainModalOpen(false);
  }

  function openCreateDomainAddress(p: DomainMailProvider) {
    const defaultDom = p.default_domain || p.domains[0] || "";
    const randSupported = p.random_subdomain_domains.includes(defaultDom);
    setCreateAddrProvider(p);
    setLastCreatedEmail("");
    setCreateAddrForm({
      name: "",
      domain: defaultDom,
      label: "",
      enable_random_subdomain: p.enable_random_subdomain && randSupported,
    });
  }

  async function doCopyEmail(email: string) {
    const ok = await copyText(email);
    if (ok) {
      setCopiedEmail(email);
      toast(tr("已复制 {0}", email));
      window.setTimeout(() => setCopiedEmail((cur) => (cur === email ? "" : cur)), 1800);
    } else {
      toast(tr("复制失败，请手动复制"), true);
    }
  }

  function resetImportFilesState(options?: { forceClearText?: boolean; keepFeedback?: boolean }) {
    importReadSeqRef.current += 1;
    setImportReading(false);
    if (!options?.keepFeedback) setImportFeedback(null);
    if (importFileRef.current) importFileRef.current.value = "";
    const cleared = resolveClearImportFile(importFileState, importText, options);
    setImportFileState(cleared.nextFileState);
    setImportText(cleared.nextText);
    if (cleared.keptManualEdits) {
      toast(
        bilingual(
          "已清除文件关联，保留当前手动编辑内容",
          "Cleared file selection; kept your manual edits",
        ),
      );
    }
  }

  function clearImportFiles() {
    if (importing) return;
    resetImportFilesState();
  }

  function closeImportDialog() {
    if (importing) return;
    importReadSeqRef.current += 1;
    setImportReading(false);
    setImportFeedback(null);
    if (importFileRef.current) importFileRef.current.value = "";
    setImportOpen(false);
    setImportDragOver(false);
  }

  async function loadImportFiles(fileList: FileList | File[]) {
    if (importing) return;
    const files = Array.from(fileList).filter(Boolean);
    if (importFileRef.current) importFileRef.current.value = "";
    if (!files.length) return;
    let totalBytes = 0;
    for (const f of files) totalBytes += f.size;
    if (totalBytes === 0) {
      importReadSeqRef.current += 1;
      setImportReading(false);
      toast(bilingual("所选文件为空", "Selected file is empty"), true);
      return;
    }
    if (totalBytes > MAX_MAIL_IMPORT_FILE_BYTES) {
      importReadSeqRef.current += 1;
      setImportReading(false);
      toast(bilingual("单次导入文件总大小不能超过 25 MB", "Total import file size cannot exceed 25 MB"), true);
      return;
    }
    const seq = ++importReadSeqRef.current;
    setImportReading(true);
    setImportFeedback(null);
    try {
      const prepared = await Promise.all(
        files.map(async (f) => {
          const text = await f.text();
          return inspectImportFile(f.name, text, f.size);
        }),
      );
      if (seq !== importReadSeqRef.current) return;
      if (prepared.every((p) => !p.content.trim())) {
        toast(bilingual("文件内容为空", "File content is empty"), true);
        return;
      }

      const { fileState, textareaText } = buildImportFileState(prepared);
      setImportFileState(fileState);
      setImportText(textareaText);

      const warningCount = prepared.filter((p) => p.warning).length;
      toast(
        bilingual(
          `已载入 ${fileState.names.length === 1 ? fileState.names[0] : `${fileState.names.length} 个文件`}（约 ${fileState.lines} 条 · ${fmtBytes(totalBytes)}${warningCount ? ` · ${warningCount} 个文件存在格式提示` : ""}）`,
          `Loaded ${fileState.names.length === 1 ? fileState.names[0] : `${fileState.names.length} files`} (~${fileState.lines} entries · ${fmtBytes(totalBytes)}${warningCount ? ` · ${warningCount} file warning(s)` : ""})`,
        ),
      );
    } catch {
      if (seq !== importReadSeqRef.current) return;
      toast(
        bilingual(
          "文件读取失败，请确认是 UTF-8 编码的 TXT / CSV / TSV / JSON 文件",
          "Failed to read file; expected UTF-8 TXT / CSV / TSV / JSON",
        ),
        true,
      );
    } finally {
      if (seq === importReadSeqRef.current) {
        setImportReading(false);
      }
    }
  }

  async function doImport() {
    if (importing || importReading) return;
    const reqPayload = buildImportRequestPayload(importText, importFileState);
    if (!reqPayload.rawText && (!reqPayload.files || reqPayload.files.length === 0)) {
      toast(bilingual("请先选择导入文件或粘贴要导入的账号", "Choose a file or paste accounts to import"), true);
      return;
    }
    setImporting(true);
    setImportDragOver(false);
    setImportFeedback(null);
    try {
      const res = await importAccounts(reqPayload.rawText, importKind, importMaster, reqPayload.files);
      const imported = res.imported ?? 0;
      const invalidCount = res.invalid_count ?? (res.invalid_lines?.length ?? 0);
      const failedFiles = res.failed_files ?? [];
      const conflictCount = res.conflict_count ?? (res.conflicts?.length ?? 0);
      const topError = res.error ?? "";

      if (imported > 0) {
        setOffset(0);
        await load();
      }

      if (hasPartialImportFailure(res)) {
        setImportFeedback(res);
        if (imported > 0) {
          resetImportFilesState({ forceClearText: true, keepFeedback: true });
          const partsZh: string[] = [];
          const partsEn: string[] = [];
          if (failedFiles.length > 0) {
            partsZh.push(`${failedFiles.length} 个文件解析失败`);
            partsEn.push(`${failedFiles.length} file(s) failed`);
          }
          if (conflictCount > 0) {
            partsZh.push(`${conflictCount} 条类型冲突已跳过`);
            partsEn.push(`${conflictCount} kind conflict(s) skipped`);
          }
          if (invalidCount > 0) {
            partsZh.push(`共 ${invalidCount} 条异常`);
            partsEn.push(`${invalidCount} invalid`);
          }
          toast(
            bilingual(
              `已导入 ${imported} 个账号；${partsZh.join("，") || "存在异常记录"}`,
              `Imported ${imported} account(s); ${partsEn.join(", ") || "some entries failed"}`,
            ),
            true,
          );
        } else {
          toast(
            topError ||
              bilingual(
                `未导入任何账号${failedFiles.length ? `（${failedFiles.join(", ")} 解析失败）` : conflictCount ? `（${conflictCount} 条已有账号类型冲突）` : invalidCount ? `（${invalidCount} 条记录无法识别）` : ""}`,
                `No accounts imported${failedFiles.length ? ` (${failedFiles.join(", ")} failed)` : conflictCount ? ` (${conflictCount} kind conflict(s))` : invalidCount ? ` (${invalidCount} invalid)` : ""}`,
              ),
            true,
          );
        }
        return;
      }

      toast(tr("已导入 {0} 个账号{1}", imported, ""));
      setImportOpen(false);
      resetImportFilesState({ forceClearText: true });
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("导入失败"), true);
    } finally {
      setImporting(false);
    }
  }

  async function doSaveMaster() {
    if (!masterForm.email.trim()) {
      toast(tr("请填写主账号邮箱"), true);
      return;
    }
    try {
      await saveMaster(masterForm);
      toast(tr("主账号已保存"));
      setMasterOpen(false);
      setMasterForm({ email: "", app_password: "", imap_host: "imap.mail.me.com", imap_port: 993 });
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    }
  }

  async function doTestDomainModal() {
    if (!domainForm.base_url.trim()) {
      setDomainTestError(tr("请先填写 Worker 服务地址"));
      return;
    }
    const seq = ++domainTestSeqRef.current;
    setDomainTesting(true);
    setDomainTestError("");
    setDomainTestResult(null);
    try {
      const res = await testDomainProvider({
        provider_id: domainForm.id || undefined,
        base_url: domainForm.base_url.trim(),
        admin_password: domainForm.admin_password,
        clear_admin_password: domainForm.clear_admin_password,
        site_password: domainForm.site_password,
        clear_site_password: domainForm.clear_site_password,
      });
      if (seq !== domainTestSeqRef.current) return;
      setDomainTestResult(res);
      setDomainForm((prev) => {
        const nextDefault =
          prev.default_domain && res.domains.includes(prev.default_domain)
            ? prev.default_domain
            : res.default_domains[0] || res.domains[0] || prev.default_domain;
        const supportsRand = res.random_subdomain_domains.includes(nextDefault);
        const resolvedUrl = res.base_url || prev.base_url;
        return {
          ...prev,
          base_url: resolvedUrl,
          probedForUrl: normalizeUiBaseUrl(resolvedUrl),
          domains: res.domains,
          random_subdomain_domains: res.random_subdomain_domains,
          default_domain: nextDefault,
          enable_random_subdomain: prev.enable_random_subdomain && supportsRand,
          disable_admin_password_check: res.disable_admin_password_check,
          server_version: res.version || prev.server_version,
        };
      });
      toast(tr("连接成功，发现 {0} 个可用域名", res.domains.length));
    } catch (err) {
      if (seq === domainTestSeqRef.current) {
        setDomainTestError(err instanceof Error ? err.message : tr("连接测试失败"));
      }
    } finally {
      if (seq === domainTestSeqRef.current) {
        setDomainTesting(false);
      }
    }
  }

  async function doSaveDomainProvider() {
    if (!domainForm.base_url.trim()) {
      toast(tr("请先填写 Worker 服务地址"), true);
      return;
    }
    const normCurrentUrl = normalizeUiBaseUrl(domainForm.base_url);
    const probeMatchesUrl = Boolean(domainForm.probedForUrl && domainForm.probedForUrl === normCurrentUrl);
    const parsedLength = Math.max(4, Math.min(30, Number.parseInt(domainForm.name_length, 10) || 10));
    setDomainSaving(true);
    try {
      await saveDomainProvider({
        id: domainForm.id || undefined,
        name: domainForm.name.trim(),
        base_url: domainForm.base_url.trim(),
        admin_password: domainForm.admin_password,
        clear_admin_password: domainForm.clear_admin_password,
        site_password: domainForm.site_password,
        clear_site_password: domainForm.clear_site_password,
        default_domain: domainForm.default_domain.trim(),
        domains: probeMatchesUrl && domainForm.domains.length ? domainForm.domains : undefined,
        random_subdomain_domains: probeMatchesUrl ? domainForm.random_subdomain_domains : undefined,
        enable_prefix: domainForm.enable_prefix,
        enable_random_subdomain: domainForm.enable_random_subdomain,
        name_prefix: domainForm.name_prefix.trim(),
        name_length: parsedLength,
        auto_create_on_lease: domainForm.auto_create_on_lease,
        enabled: domainForm.enabled,
        disable_admin_password_check: probeMatchesUrl ? domainForm.disable_admin_password_check : undefined,
        server_version: probeMatchesUrl && domainForm.server_version ? domainForm.server_version : undefined,
      });
      toast(tr("域名邮箱服务已保存"));
      domainTestSeqRef.current += 1;
      setDomainModalOpen(false);
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setDomainSaving(false);
    }
  }

  async function doQuickTestProvider(p: DomainMailProvider) {
    setBusyProviderId(p.id);
    try {
      const res = await testDomainProvider({ provider_id: p.id, base_url: p.base_url });
      toast(tr("连接成功，发现 {0} 个可用域名", res.domains.length));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("连接测试失败"), true);
      await load();
    } finally {
      setBusyProviderId("");
    }
  }

  async function doSyncDomainProvider(p: DomainMailProvider) {
    setBusyProviderId(p.id);
    try {
      const res = await syncDomainAddresses(p.id, 200);
      toast(tr("已同步 {0} 个域名邮箱", res.synced ?? 0));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("同步失败"), true);
    } finally {
      setBusyProviderId("");
    }
  }

  async function doDeleteDomainProvider(p: DomainMailProvider) {
    const ok = await confirm({
      title: tr("删除域名邮箱服务 {0}？", p.name || p.host),
      text: tr("将移除该服务配置与加密密码；已同步到本地的域名邮箱将无法再通过管理接口取件。"),
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      await deleteDomainProvider(p.id);
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  async function doCreateDomainAddress() {
    if (!createAddrProvider) return;
    setCreatingAddr(true);
    try {
      const res = await createDomainAddress({
        provider_id: createAddrProvider.id,
        name: createAddrForm.name.trim(),
        domain: createAddrForm.domain.trim(),
        label: createAddrForm.label.trim(),
        enable_random_subdomain: createAddrForm.enable_random_subdomain,
      });
      setLastCreatedEmail(res.email);
      setCreateAddrForm((prev) => ({ ...prev, name: "", label: "" }));
      toast(tr("已创建 {0}", res.email));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("创建失败"), true);
    } finally {
      setCreatingAddr(false);
    }
  }

  async function doDelete(row: MailAccountRow) {
    if (row.can_delete_remote) {
      setDeleteTarget(row);
      setDeleteRemoteChecked(false);
      return;
    }
    const activeUsages = row.usage_summary?.active ?? 0;
    const totalUsages = row.usage_summary?.total ?? 0;
    const usageNote =
      totalUsages > 0
        ? tr("该邮箱存在 {0} 条站点注册记录（含 {1} 条有效占用）。删除本地邮箱后将保留历史占用，重新导入同名地址仍不会重复分配给同一站点。", totalUsages, activeUsages)
        : tr("账号及其凭据会从本地缓存移除，无法撤销。");
    const ok = await confirm({
      title: tr("删除 {0}？", row.email),
      text: usageNote,
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      const res = await deleteAccount(row.email, false);
      toast(
        (res.preserved_usage_count ?? 0) > 0
          ? tr("已删除本地账号，已保留 {0} 条站点占用历史", res.preserved_usage_count ?? 0)
          : tr("已删除")
      );
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  async function doBatchDeleteAccounts() {
    if (!selectedEmails.length || batchDeleting) return;
    const ok = await confirm({
      title: tr("批量删除 {0} 个邮箱？", selectedEmails.length),
      text: tr("仅从本地邮箱池移除凭据，已存在的站点占用历史会保留以防重复注册。"),
      okText: tr("批量删除"),
      tone: "danger",
    });
    if (!ok) return;
    setBatchDeleting(true);
    try {
      const res = await batchDeleteAccounts(selectedEmails);
      toast(tr("已删除 {0} 个本地邮箱", res?.deleted ?? selectedEmails.length));
      setSelectedEmails([]);
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("批量删除失败"), true);
    } finally {
      setBatchDeleting(false);
    }
  }

  async function doConfirmDeleteRemote() {
    if (!deleteTarget) return;
    setDeletingAccount(true);
    try {
      const res = await deleteAccount(deleteTarget.email, deleteRemoteChecked);
      toast(
        res.remote_deleted
          ? tr("已从本地与 Cloudflare 服务端删除")
          : (res.preserved_usage_count ?? 0) > 0
            ? tr("已删除本地账号，已保留 {0} 条站点占用历史", res.preserved_usage_count ?? 0)
            : tr("已删除")
      );
      setDeleteTarget(null);
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    } finally {
      setDeletingAccount(false);
    }
  }

  async function doDeleteMaster(email: string) {
    const ok = await confirm({
      title: tr("删除主账号 {0}？", email),
      text: tr("绑定在该主账号下的别名将失去应用专用密码，取件会失败。"),
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      await deleteMaster(email);
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  async function doPickup(email: string) {
    const request = ++pickupRequest.current;
    setPickEmail(email);
    setPickBusy(true);
    setPickError("");
    setMessages([]);
    try {
      const next = await fetchMessages(email, 10);
      if (request === pickupRequest.current) setMessages(next);
    } catch (err) {
      if (request === pickupRequest.current) setPickError(err instanceof Error ? err.message : tr("取件失败"));
    } finally {
      if (request === pickupRequest.current) setPickBusy(false);
    }
  }

  async function doSyncPrime(id: string) {
    try {
      const res = await syncPrime(id);
      toast(tr("已同步 {0} 个别名", res.synced ?? res.count ?? 0));
      await Promise.all([load(), refreshPrime(false)]);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("同步失败"), true);
    }
  }

  async function doCreateAlias(id: string) {
    try {
      const res = await createPrimeAlias(id, "jinghong");
      toast(res.alias || res.email ? tr("已创建 {0}", res.alias ?? res.email) : tr("已创建别名"));
      await Promise.all([load(), refreshPrime(false)]);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("创建失败"), true);
    }
  }

  function openPrimeConfig() {
    setPrimeConfigForm({
      url: primeSettings.icloud_prime_url || "http://127.0.0.1:8081",
      token: "",
      clear_token: false,
    });
    setPrimeConfigOpen(true);
  }

  async function doSavePrimeConfig() {
    const cleanUrl = safeHttpUrl(primeConfigForm.url);
    if (!cleanUrl) {
      toast(tr("请输入有效的 http:// 或 https:// 服务地址"), true);
      return;
    }
    setPrimeConfigSaving(true);
    try {
      const saved = await savePrimeSettings({
        icloud_prime_url: cleanUrl,
        icloud_prime_token: primeConfigForm.clear_token ? undefined : primeConfigForm.token.trim() || undefined,
        clear_icloud_prime_token: primeConfigForm.clear_token,
      });
      setPrimeSettings(saved);
      setPrimeFrameKey((k) => k + 1);
      setPrimeConfigOpen(false);
      toast(tr("iCloud Prime 配置已保存"));
      await refreshPrime(true);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("保存失败"), true);
    } finally {
      setPrimeConfigSaving(false);
    }
  }

  const safePrimeUrl = safeHttpUrl(primeSettings.icloud_prime_url) || "http://127.0.0.1:8081";
  const primeChecking = primeLoading || !primeLoadedOnce;
  const primeConnected = primeLoadedOnce && !primeError;
  const canClearSavedPrimeToken =
    primeSettings.has_icloud_prime_token ||
    primeSettings.icloud_prime_token_unreadable ||
    primeSettings.icloud_prime_token_mismatch;
  const primeConfigUrlChanged = Boolean(
    safeHttpUrl(primeConfigForm.url) && safeHttpUrl(primeConfigForm.url) !== safePrimeUrl
  );

  const editingUrlChanged = Boolean(
    domainForm.id &&
      domainForm.originalBaseUrl &&
      normalizeUiBaseUrl(domainForm.base_url) !== normalizeUiBaseUrl(domainForm.originalBaseUrl)
  );
  const canClearSavedAdmin =
    domainForm.has_saved_admin_password || domainForm.admin_password_state === "undecryptable";
  const canClearSavedSite =
    domainForm.has_saved_site_password || domainForm.site_password_state === "undecryptable";

  const selectedCreateDomainSupportsRandSub = Boolean(
    createAddrProvider && createAddrProvider.random_subdomain_domains.includes(createAddrForm.domain)
  );
  const modalDomainSupportsRandSub = Boolean(
    !domainForm.domains.length ||
      domainForm.random_subdomain_domains.includes(domainForm.default_domain || domainForm.domains[0] || "")
  );

  const topbarActions = useMemo(
    () => (
      <>
        <Button size="sm" variant="primary" onClick={() => setImportOpen(true)} aria-label={tr("导入账号")} title={tr("导入账号")}>
          <Upload size={13} strokeWidth={1.7} />
          <span className="max-sm:hidden">{tr("导入账号")}</span>
        </Button>
        <Button size="sm" onClick={() => void loadRef.current()} disabled={loading} aria-label={tr("刷新")} title={tr("刷新")}>
          <RefreshCw size={13} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
          <span className="max-sm:hidden">{tr("刷新")}</span>
        </Button>
      </>
    ),
    [loading, localeKey]
  );
  const topbarSlot = useMemo(() => ({ actions: topbarActions }), [topbarActions]);
  useTopbarSlot(topbarSlot);

  return (
    <div className="min-h-0 flex-1 overflow-auto bg-[var(--jh-canvas)] [scrollbar-gutter:stable]">
      <div className="mx-auto flex w-full max-w-[1120px] flex-col gap-3 px-3 py-4 sm:px-5">
        <div className="flex flex-wrap items-center gap-2">
          <Segment
            value={tab}
            onChange={(v) => setTab(v)}
            options={[
              { value: "accounts", label: tr("账号池") },
              { value: "domain", label: tr("域名邮箱") },
              { value: "icloud", label: tr("iCloud 隐私邮箱") },
            ]}
          />
          <span className="flex-1" />
          <span className="font-mono text-[10px] text-tx3">
            microsoft {counts.microsoft} · icloud {counts.icloud} · {tr("域名")} {domainCount} {tr("· 共")} {counts.total}
          </span>
        </div>

        {error && (
          <p role="alert" className="rounded-md border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}

        {tab === "accounts" && (
          <>
            {(() => {
              const allTags: MailTag[] = payload?.mail_tags ?? [];
              const allVisibleSelected = rows.length > 0 && rows.every((r) => selectedEmailSet.has(r.email));
              return (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <Segment
                      value={source}
                      onChange={(v) => {
                        setSource(v);
                        setOffset(0);
                      }}
                      options={[
                        { value: "all", label: tr("全部") },
                        { value: "microsoft", label: "Microsoft" },
                        { value: "icloud", label: "iCloud" },
                        { value: "domain", label: tr("域名邮箱") },
                      ]}
                    />
                    <Select
                      value={statusFilter}
                      onChange={(v) => {
                        setStatusFilter(v as StatusFilter);
                        setOffset(0);
                      }}
                      ariaLabel={tr("状态筛选")}
                      size="sm"
                      className="w-[116px]"
                      options={[
                        { value: "all", label: tr("全部状态") },
                        { value: "ready", label: tr("就绪") },
                        { value: "invalid", label: tr("失效") },
                        { value: "missing_token", label: tr("缺少凭据") },
                      ]}
                    />
                    <Input
                      value={search}
                      onChange={(e) => {
                        setSearch(e.target.value);
                        setOffset(0);
                      }}
                      placeholder={tr("搜索邮箱 / 备注 / 来源…")}
                      className="max-w-[260px]"
                      aria-label={tr("搜索邮箱账号")}
                    />
                  </div>

                  <TagFilterBar
                    allTags={allTags}
                    selectedTagIds={filterTagIds}
                    onToggleTag={(tid) => {
                      setFilterTagIds((prev) =>
                        prev.includes(tid) ? prev.filter((x) => x !== tid) : [...prev, tid]
                      );
                      setOffset(0);
                    }}
                    onClear={() => {
                      setFilterTagIds([]);
                      setOffset(0);
                    }}
                    onOpenManager={() => setTagManagerOpen(true)}
                  />

                  {selectedEmails.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2 rounded-lg border border-accent/35 bg-accent/8 px-3 py-1.5 text-[11px]">
                      <span className="font-medium text-tx">{tr("已选 {0} 个邮箱", selectedEmails.length)}</span>
                      <Button size="sm" onClick={() => setBatchTagsMode("add")}>
                        <Tag size={11} strokeWidth={1.7} />
                        {tr("批量添加标签")}
                      </Button>
                      <Button size="sm" onClick={() => setBatchTagsMode("remove")}>
                        {tr("批量移除标签")}
                      </Button>
                      <Button size="sm" variant="danger" disabled={batchDeleting} onClick={() => void doBatchDeleteAccounts()}>
                        <Trash2 size={11} strokeWidth={1.7} />
                        {batchDeleting ? tr("删除中…") : tr("批量删除")}
                      </Button>
                      <button
                        type="button"
                        onClick={() => setSelectedEmails([])}
                        className="ml-auto text-[10.5px] text-tx3 hover:text-tx"
                      >
                        {tr("取消选择")}
                      </button>
                    </div>
                  )}

                  <p className="text-[10px] text-tx3 min-[720px]:hidden">{tr("左右滑动查看邮箱状态和操作")}</p>
                  <div className="jh-surface overflow-hidden rounded-[11px]">
                    <div className="overflow-x-auto">
                    <table className="w-full min-w-[940px] table-fixed border-collapse text-left">
                      <thead>
                        <tr>
                          <th style={{ width: "4%" }} className="h-9 border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-2.5">
                            <Checkbox
                              checked={allVisibleSelected}
                              onChange={(checked) => {
                                if (checked) {
                                  setSelectedEmails(rows.map((r) => r.email));
                                } else {
                                  setSelectedEmails([]);
                                }
                              }}
                              label={tr("全选当前页")}
                            />
                          </th>
                          {[
                            [tr("邮箱 / 备注"), "24%"],
                            [tr("标签"), "16%"],
                            [tr("站点占用"), "13%"],
                            [tr("类型"), "10%"],
                            [tr("账户状态"), "9%"],
                            [tr("同步"), "8%"],
                            ["", "16%"],
                          ].map(([label, w]) => (
                            <th
                              key={label || "actions"}
                              style={{ width: w }}
                              className="h-9 whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-2.5 text-[10px] font-semibold tracking-wide text-tx3"
                            >
                              {label}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {rows.map((row) => {
                          const st = statusTone(row);
                          const isChecked = selectedEmailSet.has(row.email);
                          const rowTags = row.tags ?? [];
                          return (
                            <tr key={row.email} className="border-b border-line last:border-0 hover:bg-accent/6">
                              <td className="px-2.5 py-2">
                                <Checkbox
                                  checked={isChecked}
                                  onChange={(checked) =>
                                    setSelectedEmails((prev) =>
                                      checked
                                        ? prev.includes(row.email)
                                          ? prev
                                          : [...prev, row.email]
                                        : prev.filter((x) => x !== row.email)
                                    )
                                  }
                                  label={tr("选择 {0}", row.email)}
                                />
                              </td>
                              <td className="px-2.5 py-2">
                                <div className="truncate font-mono text-[10.5px] text-tx" title={row.email}>
                                  {row.email}
                                </div>
                                {row.label && (
                                  <div className="truncate text-[9.5px] text-tx3" title={row.label}>
                                    {row.label}
                                  </div>
                                )}
                              </td>
                              <td className="px-2.5 py-2">
                                <div className="flex flex-wrap items-center gap-1">
                                  {rowTags.slice(0, 3).map((tag) => (
                                    <TagChip key={tag.id} tag={tag} />
                                  ))}
                                  {rowTags.length > 3 && (
                                    <span className="text-[9.5px] text-tx3">+{rowTags.length - 3}</span>
                                  )}
                                  <button
                                    type="button"
                                    onClick={() => setEditingTagsAccount(row)}
                                    className="rounded px-1 text-[9.5px] text-tx3 hover:bg-accent/10 hover:text-accent"
                                    aria-label={tr("编辑 {0} 的标签", row.email)}
                                  >
                                    {rowTags.length ? "+" : tr("打标签")}
                                  </button>
                                </div>
                              </td>
                              <td className="px-2.5 py-2">
                                <UsageSummaryCell
                                  summary={row.usage_summary}
                                  onClick={() => setUsageDetailEmail(row.email)}
                                />
                              </td>
                              <td className="px-2.5 py-2">
                                <Pill tone={row.source === "domain" ? "accent" : "idle"}>{kindLabel(row)}</Pill>
                              </td>
                              <td className="px-2.5 py-2">
                                <Pill tone={st.tone}>{st.text}</Pill>
                                {row.last_error && (
                                  <div className="mt-1 truncate text-[9px] text-danger" title={row.last_error}>
                                    {row.last_error}
                                  </div>
                                )}
                              </td>
                              <td className="px-2.5 py-2 font-mono text-[10px] text-tx3">
                                {row.synced_at ? fmtRelative(row.synced_at) : "—"}
                              </td>
                              <td className="px-2.5 py-2">
                                <div className="flex justify-end gap-0.5">
                                  <IconButton
                                    label={tr("编辑 {0} 的标签", row.email)}
                                    onClick={() => setEditingTagsAccount(row)}
                                  >
                                    <Tag size={13} strokeWidth={1.7} />
                                  </IconButton>
                                  <IconButton label={tr("复制 {0}", row.email)} onClick={() => void doCopyEmail(row.email)}>
                                    {copiedEmail === row.email ? <Check size={13} strokeWidth={1.7} /> : <Copy size={13} strokeWidth={1.7} />}
                                  </IconButton>
                                  <IconButton label={tr("取件 {0}", row.email)} onClick={() => void doPickup(row.email)}>
                                    <Inbox size={13} strokeWidth={1.7} />
                                  </IconButton>
                                  <IconButton
                                    label={tr("删除 {0}", row.email)}
                                    onClick={() => void doDelete(row)}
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
                            <td colSpan={8}>
                              {loading ? (
                                <div className="py-8 text-center text-[11px] text-tx3">{tr("正在读取账号池…")}</div>
                              ) : (
                                <EmptyState
                                  icon={Inbox}
                                  title={search || source !== "all" || statusFilter !== "all" || filterTagIds.length > 0 ? tr("没有匹配的账号") : tr("账号池为空")}
                                  desc={tr("导入 Microsoft / iCloud / 域名 JWT 账号，或配置 Cloudflare 域名邮箱服务后即可取件。")}
                                >
                                  <div className="flex flex-wrap justify-center gap-1.5">
                                    {(search || source !== "all" || statusFilter !== "all" || filterTagIds.length > 0) && (
                                      <Button
                                        size="sm"
                                        onClick={() => {
                                          setSearch("");
                                          setSource("all");
                                          setStatusFilter("all");
                                          setFilterTagIds([]);
                                          setOffset(0);
                                        }}
                                      >
                                        {tr("清除筛选")}
                                      </Button>
                                    )}
                                    <Button size="sm" onClick={() => setImportOpen(true)}>
                                      {tr("导入账号")}
                                    </Button>
                                    <Button size="sm" variant="primary" onClick={openNewDomainProvider}>
                                      {tr("配置域名邮箱")}
                                    </Button>
                                  </div>
                                </EmptyState>
                              )}
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                    </div>
                    <PaginationBar
                      page={Math.floor(offset / PAGE) + 1}
                      pageSize={PAGE}
                      total={total}
                      disabled={loading}
                      onPageChange={(nextPage) => setOffset(Math.max(0, nextPage - 1) * PAGE)}
                    />
                  </div>
                </>
              );
            })()}
          </>
        )}

        {tab === "domain" && (
          <Panel
            title={tr("Cloudflare 域名邮箱服务（cloudflare_temp_email）")}
            extra={
              <span className="inline-flex items-center gap-2">
                <span>{tr("{0} 个", domainProviders.length)}</span>
                <Button size="sm" variant="primary" onClick={openNewDomainProvider}>
                  <Plus size={12} strokeWidth={1.8} />
                  {tr("添加域名邮箱")}
                </Button>
              </span>
            }
          >
            {domainProviders.length ? (
              <div className="flex flex-col divide-y divide-line">
                {domainProviders.map((p) => {
                  const st = providerStatus(p);
                  const isBusy = busyProviderId === p.id;
                  const canAdmin = p.has_admin_password || p.disable_admin_password_check;
                  return (
                    <div key={p.id} className="flex flex-col gap-2 py-2.5 first:pt-1 last:pb-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="truncate text-[12px] font-medium text-tx">{p.name}</span>
                            <Pill tone={st.tone}>{st.text}</Pill>
                            {p.auto_create_on_lease && p.enabled && (
                              <Pill tone="accent">{tr("租用自动创建")}</Pill>
                            )}
                          </div>
                          <div className="mt-0.5 truncate font-mono text-[10px] text-tx3" title={p.base_url}>
                            {p.base_url}
                          </div>
                        </div>
                        <div className="flex flex-wrap items-center gap-1">
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={isBusy || !canAdmin}
                            onClick={() => openCreateDomainAddress(p)}
                          >
                            <Plus size={12} strokeWidth={1.7} />
                            {tr("新建邮箱")}
                          </Button>
                          <Button
                            size="sm"
                            disabled={isBusy || !canAdmin}
                            onClick={() => void doSyncDomainProvider(p)}
                          >
                            <RefreshCw size={12} strokeWidth={1.7} className={isBusy ? "animate-spin" : undefined} />
                            {tr("同步地址")}
                          </Button>
                          <Button size="sm" disabled={isBusy} onClick={() => void doQuickTestProvider(p)}>
                            <PlugZap size={12} strokeWidth={1.7} />
                            {tr("测试")}
                          </Button>
                          <IconButton label={tr("编辑 {0}", p.name)} onClick={() => openEditDomainProvider(p)}>
                            <Pencil size={13} strokeWidth={1.7} />
                          </IconButton>
                          <IconButton
                            label={tr("删除域名邮箱服务 {0}", p.name)}
                            onClick={() => void doDeleteDomainProvider(p)}
                            className="hover:bg-danger/12 hover:text-danger"
                          >
                            <Trash2 size={13} strokeWidth={1.7} />
                          </IconButton>
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-tx3">
                        {p.domains.length ? (
                          p.domains.map((dom) => (
                            <span
                              key={dom}
                              className={
                                dom === p.default_domain
                                  ? "rounded border border-accent/35 bg-accent/10 px-1.5 py-0.5 font-mono text-[9.5px] text-accent"
                                  : "rounded border border-line bg-panel2 px-1.5 py-0.5 font-mono text-[9.5px] text-tx2"
                              }
                            >
                              @{dom}
                              {dom === p.default_domain ? ` · ${tr("默认")}` : ""}
                            </span>
                          ))
                        ) : (
                          <span>{tr("尚未拉取域名，点击「测试」自动获取服务端域名列表")}</span>
                        )}
                        <span className="flex-1" />
                        <span className="font-mono text-[9.5px] text-tx3">
                          {p.has_admin_password
                            ? `${tr("管理密码")}: ${p.masked_admin_password}`
                            : p.disable_admin_password_check
                              ? tr("服务端免管理密码")
                              : tr("未配置管理密码")}
                          {p.has_site_password ? ` · ${tr("站点密码已配")}` : ""}
                        </span>
                      </div>

                      {p.last_error && (
                        <p className="text-[10px] text-danger" title={p.last_error}>
                          {p.last_error}
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              <EmptyState
                icon={Globe}
                title={tr("尚未配置域名邮箱服务")}
                desc={tr(
                  "接入自建 dreamhunter2333/cloudflare_temp_email Worker 后，支持自动发现域名、按需生成新邮箱、同步地址池与 Catch-All 自动收件。无管理员密码时也可在「导入账号」中直接导入单地址 JWT。"
                )}
              >
                <Button size="sm" variant="primary" onClick={openNewDomainProvider}>
                  <Plus size={13} strokeWidth={1.7} />
                  {tr("添加域名邮箱服务")}
                </Button>
              </EmptyState>
            )}
          </Panel>
        )}

        {tab === "icloud" && (
          <div className="flex flex-col gap-2.5">
            <div className="grid items-start gap-2.5 lg:grid-cols-2">
              <Panel
                title={tr("iCloud 主账号")}
                extra={
                  <span className="inline-flex items-center gap-2">
                    <span>{tr("{0} 个", masters.length)}</span>
                    <Button size="sm" variant="primary" onClick={() => setMasterOpen(true)}>
                      <Plus size={12} strokeWidth={1.8} />
                      {tr("添加主账号")}
                    </Button>
                  </span>
                }
              >
                {masters.length ? (
                  masters.map((m) => (
                    <div key={m.email} className="flex items-center gap-2 border-b border-line py-1.5 last:border-0">
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-mono text-[10.5px] text-tx">{m.email}</div>
                        <div className="text-[9.5px] text-tx3">
                          {m.imap_host || "imap.mail.me.com"}:{m.imap_port ?? 993} ·{" "}
                          {m.has_app_password || m.masked_password ? tr("已配置专用密码") : tr("缺少专用密码")}
                        </div>
                      </div>
                      <Pill tone={m.has_app_password || m.masked_password ? "ok" : "warn"}>
                        {m.has_app_password || m.masked_password ? tr("就绪") : tr("待补全")}
                      </Pill>
                      <IconButton
                        label={tr("删除主账号 {0}", m.email)}
                        onClick={() => void doDeleteMaster(m.email)}
                        className="hover:bg-danger/12 hover:text-danger"
                      >
                        <Trash2 size={13} strokeWidth={1.7} />
                      </IconButton>
                    </div>
                  ))
                ) : (
                  <EmptyState icon={Server} title={tr("尚未配置主账号")} desc={tr("添加 Apple 应用专用密码后可读取其名下所有隐藏邮箱别名。")}>
                    <Button size="sm" onClick={() => setMasterOpen(true)}>
                      <Plus size={13} strokeWidth={1.7} />
                      {tr("添加主账号")}
                    </Button>
                  </EmptyState>
                )}
              </Panel>

              <Panel title={tr("iCloud Prime 管理台")} extra={tr("{0} 个", prime.length)}>
                <div className="mb-2.5 rounded-md border border-line bg-panel2 px-2.5 py-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-[11.5px] font-medium text-tx">iCloud Prime</span>
                    <Pill tone="accent">{tr("开源配套")}</Pill>
                    <Pill tone={primeChecking ? "idle" : primeConnected ? "ok" : primeError ? "warn" : "idle"}>
                      {primeChecking ? tr("检测中…") : primeConnected ? tr("已连接") : tr("未连接")}
                    </Pill>
                    <span className="flex-1" />
                    <a
                      href={ICLOUD_PRIME_REPO_URL}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="inline-flex items-center gap-1 font-mono text-[10px] text-accent hover:underline"
                    >
                      JamesZhaoY/icloud-prime
                      <ExternalLink size={10} strokeWidth={1.7} />
                    </a>
                  </div>
                  <p className="mt-1 text-[10px] leading-relaxed text-tx3">
                    {tr("自建 iCloud 隐藏邮箱管理项目：支持多账号管理、两阶段 Apple ID 登录、批量/定时建别名与固定取件链接。")}
                  </p>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <Button
                      size="sm"
                      variant={primeEmbedOpen ? "primary" : "outline"}
                      onClick={() => setPrimeEmbedOpen((v) => !v)}
                    >
                      <AppWindow size={12} strokeWidth={1.7} />
                      {primeEmbedOpen ? tr("收起内嵌管理台") : tr("展开内嵌管理台")}
                    </Button>
                    <Button size="sm" onClick={openPrimeConfig}>
                      <Settings2 size={12} strokeWidth={1.7} />
                      {tr("配置服务")}
                    </Button>
                    <Button size="sm" disabled={primeLoading} onClick={() => void refreshPrime(true)}>
                      <RefreshCw size={12} strokeWidth={1.7} className={primeLoading ? "animate-spin" : undefined} />
                      {tr("重新检测")}
                    </Button>
                    <a
                      href={safePrimeUrl}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line-strong px-2 text-[10.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                    >
                      <ExternalLink size={11} strokeWidth={1.7} />
                      {tr("新窗口打开")}
                    </a>
                  </div>
                  <div className="mt-1.5 truncate font-mono text-[9.5px] text-tx3" title={safePrimeUrl}>
                    {tr("服务地址")}: {safePrimeUrl}
                    {primeSettings.has_icloud_prime_token
                      ? ` · Token ${primeSettings.masked_icloud_prime_token}`
                      : primeSettings.icloud_prime_token_unreadable
                        ? ` · ${tr("已存密文无法解密，请重填或清除")}`
                        : ""}
                  </div>
                </div>

                {prime.length ? (
                  <>
                    {prime.map((p) => {
                      const pickupCount = Number(p.pickup_alias_count ?? 0);
                      const hasPickupOnly = Boolean(
                        !p.has_cookies && (p.pickup_only || p.has_pickup_url || pickupCount > 0 || p.has_app_password)
                      );
                      const statusTone = p.has_cookies || hasPickupOnly ? "ok" : "warn";
                      const statusLabel = p.has_cookies
                        ? tr("已登录")
                        : hasPickupOnly
                          ? tr("可取件")
                          : tr("无 Cookie");
                      const statusNote = p.has_cookies
                        ? pickupCount > 0
                          ? tr("已同步 {0} 个固定取件链接", pickupCount)
                          : ""
                        : hasPickupOnly
                          ? pickupCount > 0
                            ? tr("已有 {0} 个固定取件链接，Cookie 失效仍可取件；仅同步/建别名需重新登录", pickupCount)
                            : p.has_pickup_url
                              ? tr("已绑定固定取件链接，Cookie 失效仍可取件；仅同步/建别名需重新登录")
                              : tr("已配置专用密码，仍可正常取件；仅同步/建别名需重新登录")
                          : tr("尚未登录且无已同步的固定取件链接，请在管理台完成 Apple ID 登录");
                      return (
                        <div key={p.id} className="flex flex-wrap items-center gap-2 border-b border-line py-1.5 last:border-0">
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-[11px] text-tx">{p.name || p.email || p.id}</div>
                            <div className="truncate font-mono text-[9.5px] text-tx3">{p.email}</div>
                            {statusNote && (
                              <div className="mt-0.5 text-[9.5px] leading-snug text-tx3" title={statusNote}>
                                {statusNote}
                              </div>
                            )}
                          </div>
                          <Pill tone={statusTone}>{statusLabel}</Pill>
                          <Button size="sm" onClick={() => void doSyncPrime(p.id)}>
                            {tr("同步")}
                          </Button>
                          <Button
                            size="sm"
                            title={!p.has_cookies ? tr("新建隐藏邮箱别名需要先在管理台登录 Apple ID") : undefined}
                            onClick={() => void doCreateAlias(p.id)}
                          >
                            {tr("建别名")}
                          </Button>
                        </div>
                      );
                    })}
                    <p className="mt-2 text-[9.5px] text-tx3">{tr("同步会把别名写入账号池，可在「账号池」中取件。")}</p>
                  </>
                ) : (
                  <div className="py-1.5 text-[10.5px] text-tx3">
                    {primeChecking
                      ? tr("正在检测本地 iCloud Prime 服务…")
                      : primeError
                        ? tr("暂未连上 {0}。部署或启动 iCloud Prime 后点击「重新检测」即可同步别名，或直接展开内嵌管理台。", safePrimeUrl)
                        : tr("服务已连通，尚未添加 iCloud 账号，可展开内嵌管理台完成 Apple ID 登录。")}
                  </div>
                )}
              </Panel>
            </div>

            {primeEmbedOpen && (
              <Panel
                title={tr("iCloud Prime 内嵌管理台")}
                extra={
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="hidden font-mono text-[9.5px] text-tx3 sm:inline">{safePrimeUrl}</span>
                    <Button size="sm" onClick={() => setPrimeFrameKey((k) => k + 1)}>
                      <RefreshCw size={11} strokeWidth={1.7} />
                      {tr("刷新")}
                    </Button>
                    <a
                      href={safePrimeUrl}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line-strong px-2 text-[10.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                    >
                      <ExternalLink size={11} strokeWidth={1.7} />
                      {tr("新窗口打开")}
                    </a>
                    <a
                      href={ICLOUD_PRIME_REPO_URL}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line-strong px-2 text-[10.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                    >
                      GitHub
                      <ExternalLink size={11} strokeWidth={1.7} />
                    </a>
                    <Button size="sm" onClick={() => setPrimeEmbedOpen(false)}>
                      {tr("收起")}
                    </Button>
                  </div>
                }
              >
                <div className="overflow-hidden rounded-md border border-line bg-bg">
                  <iframe
                    key={`${safePrimeUrl}:${primeFrameKey}`}
                    src={safePrimeUrl}
                    title="iCloud Prime"
                    referrerPolicy="no-referrer"
                    className="h-[680px] w-full border-0 bg-bg"
                  />
                </div>
                <p className="mt-1.5 text-[9.5px] text-tx3">
                  {tr("提示：若页面空白，请确认 iCloud Prime 已在 {0} 启动；若设置了远端访问令牌，请在内嵌页设置中或「配置服务」中填写同一 Token。", safePrimeUrl)}
                </p>
              </Panel>
            )}
          </div>
        )}
      </div>

      {/* 取件弹窗 */}
      <Dialog
        open={Boolean(pickEmail)}
        onClose={closePickup}
        title={tr("取件 {0}", pickEmail)}
        description={tr("最近 10 封邮件（自动提取验证码与验证链接）")}
        width={520}
        footer={
          <>
            {pickError && !pickBusy && (
              <Button size="sm" onClick={() => void doPickup(pickEmail)}>
                <RefreshCw size={12} strokeWidth={1.7} />
                {tr("重试")}
              </Button>
            )}
            <Button size="sm" onClick={closePickup}>{bilingual("关闭", "Close")}</Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2" aria-busy={pickBusy}>
          {pickBusy ? (
            <p role="status" className="py-6 text-center text-[11px] text-tx3">{tr("正在连接邮箱服务…")}</p>
          ) : pickError ? (
            <p role="alert" className="break-words py-3 text-[11px] text-danger">{pickError}</p>
          ) : messages.length ? (
            messages.map((msg) => <MessageCard key={`${msg.folder}:${msg.id}`} msg={msg} />)
          ) : (
            <EmptyState icon={Inbox} title={tr("没有读到邮件")} desc={tr("邮箱中暂无最近邮件。")} />
          )}
        </div>
      </Dialog>

      {/* 域名邮箱删除确认（可选远端删除） */}
      <Dialog
        open={Boolean(deleteTarget)}
        onClose={() => !deletingAccount && setDeleteTarget(null)}
        title={tr("删除 {0}？", deleteTarget?.email ?? "")}
        description={
          (deleteTarget?.usage_summary?.total ?? 0) > 0
            ? tr("默认仅移除本机缓存记录，不影响 Cloudflare 服务端已收邮件。该邮箱有 {0} 条站点注册记录，删除本地账号后仍会保留历史占用以防重新导入重复注册。", deleteTarget?.usage_summary?.total ?? 0)
            : tr("默认仅移除本机缓存记录，不影响 Cloudflare 服务端已收邮件。")
        }
        footer={
          <>
            <Button size="sm" disabled={deletingAccount} onClick={() => setDeleteTarget(null)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="danger" disabled={deletingAccount} onClick={() => void doConfirmDeleteRemote()}>
              {deletingAccount ? tr("删除中…") : tr("删除")}
            </Button>
          </>
        }
      >
        <div
          onClick={() => setDeleteRemoteChecked((v) => !v)}
          className="mt-3 flex cursor-pointer select-none items-start gap-2 rounded-md border border-line bg-panel2 px-2.5 py-2 text-[11px] text-tx2 hover:border-line-strong"
        >
          <Checkbox
            checked={deleteRemoteChecked}
            onChange={setDeleteRemoteChecked}
            tone="danger"
            label={tr("同时从 Cloudflare 服务端删除该地址与邮件（不可恢复）")}
            className="mt-0.5"
          />
          <span>{tr("同时从 Cloudflare 服务端删除该地址与邮件（不可恢复）")}</span>
        </div>
      </Dialog>

      {/* 导入账号弹窗 */}
      <Dialog
        open={importOpen}
        onClose={closeImportDialog}
        title={tr("导入邮箱账号")}
        description={bilingual(
          "支持 ---- 文本（Microsoft 4/3 段、iCloud Pickup/IMAP、域名邮箱 JWT）、Maildesk JSON 数组，以及 CSV/TSV（表头如 email,password,client_id,refresh_token 或 pickup_url / base_url,jwt）。多文件将按各自格式独立解析。",
          "Supports ---- text (Microsoft 4/3-part, iCloud Pickup/IMAP, Domain JWT), Maildesk JSON arrays, and CSV/TSV (headers e.g. email,password,client_id,refresh_token or pickup_url / base_url,jwt). Multiple files are parsed independently by format.",
        )}
        width={580}
        footer={
          <>
            <Button size="sm" onClick={closeImportDialog} disabled={importing}>
              {tr("取消")}
            </Button>
            <Button
              size="sm"
              variant="primary"
              onClick={() => void doImport()}
              disabled={!canSubmitMailImport({ importing, importReading, importText, importFileState })}
            >
              {importing
                ? tr("导入中…")
                : importReading
                  ? bilingual("读取文件中…", "Reading file…")
                  : tr("开始导入")}
            </Button>
          </>
        }
      >
        <div
          className="mt-3 flex flex-col gap-2.5"
          onDragOver={(e) => {
            e.preventDefault();
            if (importing) {
              if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
              if (importDragOver) setImportDragOver(false);
              return;
            }
            if (!importDragOver) setImportDragOver(true);
          }}
          onDragLeave={(e) => {
            if (e.currentTarget.contains(e.relatedTarget as Node | null)) return;
            setImportDragOver(false);
          }}
          onDrop={(e) => {
            e.preventDefault();
            setImportDragOver(false);
            if (importing) return;
            if (e.dataTransfer?.files?.length) {
              void loadImportFiles(e.dataTransfer.files);
            }
          }}
        >
          <input
            ref={importFileRef}
            type="file"
            multiple
            disabled={importing}
            accept=".txt,.json,.csv,.tsv,text/plain,application/json,text/csv,text/tab-separated-values"
            className="hidden"
            onChange={(e) => {
              if (importing) {
                e.currentTarget.value = "";
                return;
              }
              if (e.target.files?.length) {
                void loadImportFiles(e.target.files);
              }
            }}
          />
          <div
            className={`flex flex-wrap items-center justify-between gap-2 rounded-[9px] border border-dashed px-3 py-2.5 transition-colors ${
              importing
                ? "border-[var(--jh-line)] bg-[var(--jh-sidebar)]/40 opacity-70"
                : importDragOver
                  ? "border-[var(--jh-brand)] bg-[var(--jh-brand-soft)]"
                  : "border-[var(--jh-line-strong)] bg-[var(--jh-sidebar)]/60 hover:border-[var(--jh-brand-line)]"
            }`}
          >
            <div className="flex min-w-0 flex-1 items-center gap-2">
              <FileUp size={15} strokeWidth={1.7} className="shrink-0 text-[var(--jh-brand)]" />
              <div className="min-w-0 flex-1">
                <div className="truncate text-[11.5px] font-medium text-tx">
                  {importReading
                    ? bilingual("正在读取所选文件…", "Reading selected file(s)…")
                    : importFileState
                      ? importFileState.names.length === 1
                        ? importFileState.names[0]
                        : bilingual(`已选择 ${importFileState.names.length} 个文件`, `${importFileState.names.length} files selected`)
                      : bilingual("从本地文件导入（支持 .txt / .json / .csv / .tsv）", "Import from local file (.txt / .json / .csv / .tsv)")}
                </div>
                <div className="truncate text-[10px] text-tx3">
                  {importReading
                    ? bilingual("读取完成前将暂缓提交，可点击右侧清除取消", "Submit is paused while reading; clear to cancel")
                    : importFileState
                      ? bilingual(
                          `约 ${importFileState.lines} 条记录 · ${fmtBytes(importFileState.bytes)}${importFileState.files.length > 1 ? " · 按文件独立解析" : importFileState.largePayload ? " · 大文件直传模式" : importFileState.manuallyEdited ? " · 已手动编辑（清除文件将保留编辑内容）" : ""}`,
                          `~${importFileState.lines} entries · ${fmtBytes(importFileState.bytes)}${importFileState.files.length > 1 ? " · Parsed per file" : importFileState.largePayload ? " · Large file direct mode" : importFileState.manuallyEdited ? " · Edited (clearing file keeps edits)" : ""}`,
                        )
                      : bilingual("点击选择文件，或直接将文件拖拽到此窗口中（支持混合格式多选）", "Click to pick file(s) or drag & drop here (mixed formats supported)")}
                </div>
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              {(importFileState || importReading) && (
                <IconButton
                  size="sm"
                  label={bilingual("清除已选文件", "Clear selected file")}
                  disabled={importing}
                  onClick={() => clearImportFiles()}
                >
                  <X size={13} strokeWidth={1.8} />
                </IconButton>
              )}
              <Button
                size="sm"
                onClick={() => {
                  if (!importing) importFileRef.current?.click();
                }}
                disabled={importing}
              >
                <Upload size={12} strokeWidth={1.7} />
                {bilingual("选择文件", "Choose file")}
              </Button>
            </div>
          </div>

          {importFeedback && (
            <div className="flex flex-col gap-1.5 rounded-[8px] border border-[var(--jh-warn)]/40 bg-[var(--jh-warn-bg)]/50 p-2.5 text-[10.5px]">
              <div className="flex items-center justify-between gap-2 font-medium text-tx">
                <span>
                  {bilingual(
                    `导入结果：成功 ${importFeedback.imported ?? 0} 条${(importFeedback.invalid_count ?? importFeedback.invalid_lines?.length ?? 0) > 0 ? ` · 异常 ${importFeedback.invalid_count ?? importFeedback.invalid_lines?.length ?? 0} 条` : ""}${(importFeedback.conflict_count ?? 0) > 0 ? ` · 冲突 ${importFeedback.conflict_count} 条` : ""}${(importFeedback.failed_files?.length ?? 0) > 0 ? ` · ${importFeedback.failed_files?.length} 个文件失败` : ""}`,
                    `Import summary: ${importFeedback.imported ?? 0} imported${(importFeedback.invalid_count ?? importFeedback.invalid_lines?.length ?? 0) > 0 ? ` · ${importFeedback.invalid_count ?? importFeedback.invalid_lines?.length ?? 0} invalid` : ""}${(importFeedback.conflict_count ?? 0) > 0 ? ` · ${importFeedback.conflict_count} conflict(s)` : ""}${(importFeedback.failed_files?.length ?? 0) > 0 ? ` · ${importFeedback.failed_files?.length} failed file(s)` : ""}`,
                  )}
                </span>
                <IconButton
                  size="sm"
                  label={bilingual("关闭提示", "Dismiss summary")}
                  onClick={() => setImportFeedback(null)}
                >
                  <X size={12} strokeWidth={1.8} />
                </IconButton>
              </div>
              {importFeedback.error && (
                <div className="text-[10px] text-[var(--jh-danger)]">{importFeedback.error}</div>
              )}
              {importFeedback.file_results && importFeedback.file_results.length > 0 ? (
                <div className="flex max-h-36 flex-col gap-1 overflow-auto">
                  {importFeedback.file_results.map((fr, idx) => {
                    const lineList = formatInvalidLineList(fr.invalid_lines);
                    const hasIssue = Boolean(fr.error) || fr.invalid_count > 0 || (fr.conflict_count ?? 0) > 0;
                    return (
                      <div
                        key={`${fr.filename}-${idx}`}
                        className="flex flex-col gap-0.5 rounded-[6px] bg-[var(--jh-canvas)]/70 px-2 py-1 text-[10px]"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <span className="flex min-w-0 items-center gap-1.5 font-mono text-tx">
                            <span className="rounded bg-[var(--jh-line)] px-1 py-0.5 text-[9px] uppercase text-tx2">
                              {fr.format}
                            </span>
                            <span className="truncate">{fr.filename}</span>
                          </span>
                          <span className={hasIssue ? "text-[var(--jh-danger)]" : "text-tx2"}>
                            {fr.error
                              ? fr.error
                              : bilingual(
                                  `成功 ${fr.imported}${fr.invalid_count ? ` · 异常 ${fr.invalid_count}` : ""}${fr.conflict_count ? `（含 ${fr.conflict_count} 条类型冲突）` : ""}`,
                                  `${fr.imported} imported${fr.invalid_count ? ` · ${fr.invalid_count} invalid` : ""}${fr.conflict_count ? ` (${fr.conflict_count} conflict)` : ""}`,
                                )}
                          </span>
                        </div>
                        {!fr.error && lineList && (
                          <div className="font-mono text-[9.5px] text-tx3">
                            {bilingual(`异常行号：第 ${lineList} 行`, `Invalid lines: ${lineList}`)}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              ) : (
                importFeedback.invalid_lines &&
                importFeedback.invalid_lines.length > 0 && (
                  <div className="font-mono text-[10px] text-tx2">
                    {bilingual(
                      `异常行号：第 ${formatInvalidLineList(importFeedback.invalid_lines)} 行`,
                      `Invalid lines: ${formatInvalidLineList(importFeedback.invalid_lines)}`,
                    )}
                  </div>
                )
              )}
              {importFeedback.conflicts && importFeedback.conflicts.length > 0 && (
                <div className="flex max-h-20 flex-col gap-0.5 overflow-auto rounded-[6px] bg-[var(--jh-canvas)]/70 px-2 py-1 text-[9.5px] text-tx2">
                  {importFeedback.conflicts.slice(0, 6).map((c, idx) => (
                    <div key={`${c.email}-${c.line}-${idx}`} className="truncate font-mono">
                      {bilingual(
                        `类型冲突已保护：${c.email}（原 ${c.existing_kind} ≠ 新 ${c.incoming_kind}，第 ${c.line} 行）`,
                        `Kind conflict protected: ${c.email} (${c.existing_kind} vs ${c.incoming_kind}, line ${c.line})`,
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {importFileState?.directFilesMode ? (
            <div className="flex flex-col gap-2 rounded-[8px] border border-[var(--jh-line)] bg-[var(--jh-canvas)] p-2.5">
              {importFileState.files.length > 1 ? (
                <>
                  <div className="flex items-center justify-between text-[10px] text-tx3">
                    <span>
                      {bilingual(
                        "多文件清单（提交时将逐个按实际格式解析，不混拼内容）",
                        "Selected files (parsed individually by format on import)",
                      )}
                    </span>
                    <span className="font-mono tabular-nums">{importFileState.files.length}</span>
                  </div>
                  <div className="flex max-h-40 flex-col gap-1 overflow-auto">
                    {importFileState.files.map((f, idx) => (
                      <div
                        key={`${f.filename}-${idx}`}
                        className="flex flex-wrap items-center justify-between gap-1.5 rounded-[6px] border border-[var(--jh-line)] bg-[var(--jh-sidebar)]/50 px-2 py-1.5 text-[10.5px]"
                      >
                        <div className="flex min-w-0 items-center gap-1.5">
                          <span className="rounded bg-[var(--jh-brand-soft)] px-1.5 py-0.5 font-mono text-[9px] uppercase text-[var(--jh-brand)]">
                            {f.format}
                          </span>
                          <span className="truncate font-mono text-tx">{f.filename}</span>
                        </div>
                        <div className="flex items-center gap-2 text-[10px] text-tx3">
                          {f.warning ? (
                            <span className="text-[var(--jh-danger)]">{f.warning}</span>
                          ) : (
                            <span className="font-mono tabular-nums">
                              {bilingual(`约 ${f.entries} 条`, `~${f.entries}`)} · {fmtBytes(f.bytes)}
                            </span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                </>
              ) : (
                <>
                  <div className="flex items-center justify-between text-[10px] text-tx3">
                    <span>
                      {bilingual(
                        "文件前 10 行预览（大文件模式，点击「开始导入」将上传全部内容）",
                        "First 10 lines preview (full file will be uploaded on import)",
                      )}
                    </span>
                    <span className="font-mono tabular-nums">{importFileState.lines}</span>
                  </div>
                  <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all font-mono text-[10.5px] leading-relaxed text-tx2">
                    {importFileState.preview}
                  </pre>
                </>
              )}
            </div>
          ) : (
            <Textarea
              rows={8}
              disabled={importing || importReading}
              value={importText}
              onChange={(e) => {
                const nextVal = e.target.value;
                setImportText(nextVal);
                setImportFeedback(null);
                if (importFileState) {
                  const nextFs = resolveImportTextChange(importFileState, nextVal);
                  setImportFileState(nextFs);
                  if (!nextFs && importFileRef.current) {
                    importFileRef.current.value = "";
                  }
                }
              }}
              placeholder={
                "email----password----client_id----refresh_token\n" +
                "email,password,client_id,refresh_token\n" +
                "alias@icloud.com----https://.../api/pickup/<64hex>\n" +
                "user@example.com----https://mail-api.example.com----eyJhbGci..."
              }
              className="font-mono text-[10.5px]"
              aria-label={tr("导入内容")}
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[10px] text-tx3">{tr("默认类型")}</span>
            <Segment
              value={importKind}
              onChange={setImportKind}
              options={[
                { value: "auto", label: tr("自动") },
                { value: "microsoft", label: "Microsoft" },
                { value: "icloud", label: "iCloud" },
                { value: "domain", label: tr("域名邮箱") },
              ]}
            />
            {!!masters.length && (
              <Select
                value={importMaster}
                onChange={setImportMaster}
                ariaLabel={tr("绑定 iCloud 主账号")}
                size="sm"
                className="w-auto min-w-[150px] max-w-[240px]"
                options={[
                  { value: "", label: tr("不绑定主账号") },
                  ...masters.map((m) => ({ value: m.email, label: m.email })),
                ]}
              />
            )}
            {!importFileState?.directFilesMode && importText.length > 0 && (
              <Button
                size="sm"
                className="ml-auto"
                disabled={importing || importReading}
                onClick={() => resetImportFilesState({ forceClearText: true })}
              >
                {bilingual("清空文本", "Clear text")}
              </Button>
            )}
          </div>
        </div>
      </Dialog>

      {/* 添加 / 编辑域名邮箱服务弹窗 */}
      <Dialog
        open={domainModalOpen}
        onClose={closeDomainModal}
        title={domainForm.id ? tr("编辑域名邮箱服务") : tr("添加域名邮箱服务")}
        description={tr("兼容 dreamhunter2333/cloudflare_temp_email 部署的 Worker API，密码使用本机主密钥加密保存。")}
        width={520}
        footer={
          <>
            <Button size="sm" disabled={domainSaving} onClick={closeDomainModal}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" disabled={domainSaving} onClick={() => void doSaveDomainProvider()}>
              {domainSaving ? tr("保存中…") : tr("保存")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2.5">
          <div className="grid gap-2 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              {tr("服务名称（可选）")}
              <Input
                value={domainForm.name}
                onChange={(e) => setDomainForm({ ...domainForm, name: e.target.value })}
                placeholder={tr("例如：主域名邮箱")}
              />
            </label>
            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              {tr("Worker API 地址（HTTPS）")}
              <Input
                value={domainForm.base_url}
                onChange={(e) => {
                  const nextUrl = e.target.value;
                  const nextNorm = normalizeUiBaseUrl(nextUrl);
                  domainTestSeqRef.current += 1;
                  setDomainTesting(false);
                  setDomainTestResult(null);
                  setDomainTestError("");
                  setDomainForm((prev) => {
                    const urlSwitched = Boolean(prev.probedForUrl && prev.probedForUrl !== nextNorm);
                    return {
                      ...prev,
                      base_url: nextUrl,
                      ...(urlSwitched
                        ? {
                            probedForUrl: "",
                            domains: [],
                            random_subdomain_domains: [],
                            default_domain: "",
                            server_version: "",
                            disable_admin_password_check: false,
                          }
                        : {}),
                    };
                  });
                }}
                placeholder="https://mail-api.example.com"
                className="font-mono"
              />
            </label>
          </div>

          {editingUrlChanged && (
            <p className="rounded border border-amber/30 bg-amber/10 px-2 py-1 text-[10px] text-amber">
              {tr("已修改服务地址：为防止凭据外发，旧密码不会被复用，请重新填写或点击下方清除旧密码。")}
            </p>
          )}

          <div className="grid gap-2 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              <span className="flex items-center justify-between gap-1">
                <span>{tr("管理员密码（x-admin-auth）")}</span>
                {canClearSavedAdmin && (
                  <button
                    type="button"
                    onClick={() =>
                      setDomainForm((f) => ({
                        ...f,
                        clear_admin_password: !f.clear_admin_password,
                        admin_password: "",
                      }))
                    }
                    className="text-[9.5px] text-accent hover:underline"
                  >
                    {domainForm.clear_admin_password ? tr("撤销清除") : tr("清除已存密码")}
                  </button>
                )}
              </span>
              <Input
                type="password"
                value={domainForm.admin_password}
                disabled={domainForm.clear_admin_password}
                onChange={(e) =>
                  setDomainForm({ ...domainForm, admin_password: e.target.value, clear_admin_password: false })
                }
                placeholder={
                  domainForm.clear_admin_password
                    ? tr("保存后将清除管理员密码")
                    : domainForm.admin_password_state === "undecryptable"
                      ? tr("已存密文无法解密，请重填或清除")
                      : domainForm.has_saved_admin_password && !editingUrlChanged
                        ? tr("已保存（{0}），留空不变", domainForm.masked_admin_password)
                        : tr("对应 Worker ADMIN_PASSWORDS")
                }
              />
            </label>

            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              <span className="flex items-center justify-between gap-1">
                <span>{tr("站点访问密码（可选，x-custom-auth）")}</span>
                {canClearSavedSite && (
                  <button
                    type="button"
                    onClick={() =>
                      setDomainForm((f) => ({
                        ...f,
                        clear_site_password: !f.clear_site_password,
                        site_password: "",
                      }))
                    }
                    className="text-[9.5px] text-accent hover:underline"
                  >
                    {domainForm.clear_site_password ? tr("撤销清除") : tr("清除")}
                  </button>
                )}
              </span>
              <Input
                type="password"
                value={domainForm.site_password}
                disabled={domainForm.clear_site_password}
                onChange={(e) =>
                  setDomainForm({ ...domainForm, site_password: e.target.value, clear_site_password: false })
                }
                placeholder={
                  domainForm.clear_site_password
                    ? tr("保存后将清除站点密码")
                    : domainForm.site_password_state === "undecryptable"
                      ? tr("已存密文无法解密，请重填或清除")
                      : domainForm.has_saved_site_password && !editingUrlChanged
                        ? tr("已保存（{0}），留空不变", domainForm.masked_site_password)
                        : tr("站点开启 PASSWORDS 时填写")
                }
              />
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" disabled={domainTesting} onClick={() => void doTestDomainModal()}>
              <PlugZap size={12} strokeWidth={1.7} />
              {domainTesting ? tr("测试中…") : tr("测试连接并拉取域名")}
            </Button>
            {domainTestResult && (
              <span className="text-[10px] text-teal">
                {tr(
                  "已连通 · {0} 个域名{1}",
                  domainTestResult.domains.length,
                  domainTestResult.version ? ` · ${domainTestResult.version}` : ""
                )}
              </span>
            )}
            {domainTestError && <span className="text-[10px] text-danger">{domainTestError}</span>}
          </div>

          <div className="grid gap-2 sm:grid-cols-3">
            <div className="flex flex-col gap-1 text-[10px] text-tx3 sm:col-span-1">
              <span>{tr("默认域名")}</span>
              {domainForm.domains.length > 0 ? (
                <Select
                  value={domainForm.default_domain}
                  onChange={(nextDom) => {
                    setDomainForm((prev) => ({
                      ...prev,
                      default_domain: nextDom,
                      enable_random_subdomain:
                        prev.enable_random_subdomain && prev.random_subdomain_domains.includes(nextDom),
                    }));
                  }}
                  ariaLabel={tr("默认域名")}
                  mono
                  options={domainForm.domains.map((dom) => ({ value: dom, label: dom }))}
                />
              ) : (
                <Input
                  aria-label={tr("默认域名")}
                  value={domainForm.default_domain}
                  onChange={(e) => setDomainForm({ ...domainForm, default_domain: e.target.value })}
                  placeholder="example.com"
                  className="font-mono"
                />
              )}
            </div>

            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              {tr("随机名前缀（可选）")}
              <Input
                value={domainForm.name_prefix}
                onChange={(e) => setDomainForm({ ...domainForm, name_prefix: e.target.value })}
                placeholder="jh"
                className="font-mono"
              />
            </label>

            <label className="flex flex-col gap-1 text-[10px] text-tx3">
              {tr("随机名长度（4–30）")}
              <Input
                type="number"
                min={4}
                max={30}
                value={domainForm.name_length}
                onChange={(e) => setDomainForm({ ...domainForm, name_length: e.target.value })}
                onBlur={() =>
                  setDomainForm((prev) => ({
                    ...prev,
                    name_length: String(Math.max(4, Math.min(30, Number.parseInt(prev.name_length, 10) || 10))),
                  }))
                }
              />
            </label>
          </div>

          <div className="flex flex-col gap-1.5 rounded-md border border-line bg-panel2 px-2.5 py-2">
            <div className="flex items-center justify-between gap-2 text-[11px] text-tx2">
              <span>{tr("Agent 租用时自动创建新域名邮箱")}</span>
              <Switch
                on={domainForm.auto_create_on_lease}
                onToggle={() => setDomainForm((f) => ({ ...f, auto_create_on_lease: !f.auto_create_on_lease }))}
                label={tr("Agent 租用时自动创建新域名邮箱")}
              />
            </div>
            <div className="flex items-center justify-between gap-2 text-[11px] text-tx2">
              <span>{tr("启用服务端全局前缀（enablePrefix）")}</span>
              <Switch
                on={domainForm.enable_prefix}
                onToggle={() => setDomainForm((f) => ({ ...f, enable_prefix: !f.enable_prefix }))}
                label={tr("启用服务端全局前缀")}
              />
            </div>
            <div className="flex items-center justify-between gap-2 text-[11px] text-tx2">
              <div className="min-w-0">
                <div>{tr("默认启用随机二级域名")}</div>
                {domainForm.domains.length > 0 && !modalDomainSupportsRandSub && (
                  <div className="text-[9.5px] text-amber">
                    {tr("服务端未对当前域名启用 RANDOM_SUBDOMAIN_DOMAINS")}
                  </div>
                )}
              </div>
              <Switch
                on={domainForm.enable_random_subdomain}
                onToggle={() =>
                  setDomainForm((f) => ({ ...f, enable_random_subdomain: !f.enable_random_subdomain }))
                }
                label={tr("默认启用随机二级域名")}
              />
            </div>
            <div className="flex items-center justify-between gap-2 text-[11px] text-tx2">
              <span>{tr("启用该域名邮箱服务")}</span>
              <Switch
                on={domainForm.enabled}
                onToggle={() => setDomainForm((f) => ({ ...f, enabled: !f.enabled }))}
                label={tr("启用该域名邮箱服务")}
              />
            </div>
          </div>
        </div>
      </Dialog>

      {/* 新建域名邮箱弹窗 */}
      <Dialog
        open={Boolean(createAddrProvider)}
        onClose={() => !creatingAddr && setCreateAddrProvider(null)}
        title={tr("新建域名邮箱 · {0}", createAddrProvider?.name ?? "")}
        description={tr("用户名留空将由系统自动生成安全随机前缀，创建后自动写入本地账号池。")}
        width={440}
        footer={
          <>
            <Button size="sm" disabled={creatingAddr} onClick={() => setCreateAddrProvider(null)}>
              {bilingual("关闭", "Close")}
            </Button>
            <Button size="sm" variant="primary" disabled={creatingAddr} onClick={() => void doCreateDomainAddress()}>
              {creatingAddr ? tr("创建中…") : tr("立即创建")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2">
          <div className="flex flex-col gap-1 text-[10px] text-tx3">
            <span>{tr("域名")}</span>
            {createAddrProvider && createAddrProvider.domains.length > 0 ? (
              <Select
                value={createAddrForm.domain}
                onChange={(nextDom) => {
                  const canRand = Boolean(createAddrProvider?.random_subdomain_domains.includes(nextDom));
                  setCreateAddrForm((prev) => ({
                    ...prev,
                    domain: nextDom,
                    enable_random_subdomain: prev.enable_random_subdomain && canRand,
                  }));
                }}
                ariaLabel={tr("域名")}
                mono
                options={createAddrProvider.domains.map((dom) => ({ value: dom, label: `@${dom}` }))}
              />
            ) : (
              <Input
                aria-label={tr("域名")}
                value={createAddrForm.domain}
                onChange={(e) => setCreateAddrForm({ ...createAddrForm, domain: e.target.value })}
                placeholder="example.com"
                className="font-mono"
              />
            )}
          </div>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("用户名（可选，留空自动随机）")}
            <Input
              value={createAddrForm.name}
              onChange={(e) => setCreateAddrForm({ ...createAddrForm, name: e.target.value })}
              placeholder={tr("例如：signup01（留空自动生成）")}
              className="font-mono"
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("备注标签（可选）")}
            <Input
              value={createAddrForm.label}
              onChange={(e) => setCreateAddrForm({ ...createAddrForm, label: e.target.value })}
              placeholder={tr("例如：测试站点 A")}
            />
          </label>
          {selectedCreateDomainSupportsRandSub && (
            <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-panel2 px-2.5 py-1.5 text-[11px] text-tx2">
              <span>{tr("使用随机二级域名")}</span>
              <Switch
                on={createAddrForm.enable_random_subdomain}
                onToggle={() =>
                  setCreateAddrForm((f) => ({ ...f, enable_random_subdomain: !f.enable_random_subdomain }))
                }
                label={tr("使用随机二级域名")}
              />
            </div>
          )}
          {lastCreatedEmail && (
            <div className="flex items-center gap-2 rounded-md border border-teal/30 bg-teal/10 px-2.5 py-1.5">
              <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-teal">{lastCreatedEmail}</span>
              <Button size="sm" onClick={() => void doCopyEmail(lastCreatedEmail)}>
                <Copy size={11} strokeWidth={1.7} />
                {tr("复制")}
              </Button>
            </div>
          )}
        </div>
      </Dialog>

      {/* 添加 iCloud 主账号弹窗 */}
      <Dialog
        open={masterOpen}
        onClose={() => setMasterOpen(false)}
        title={tr("添加 iCloud 主账号")}
        description={tr("使用 Apple 应用专用密码，可在 appleid.apple.com 生成。密码只保存在本机密文中。")}
        footer={
          <>
            <Button size="sm" onClick={() => setMasterOpen(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => void doSaveMaster()}>
              {tr("保存")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("主账号邮箱")}
            <Input
              value={masterForm.email}
              onChange={(e) => setMasterForm({ ...masterForm, email: e.target.value })}
              placeholder="you@icloud.com"
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("应用专用密码")}
            <Input
              type="password"
              value={masterForm.app_password}
              onChange={(e) => setMasterForm({ ...masterForm, app_password: e.target.value })}
              placeholder="abcd-efgh-ijkl-mnop"
            />
          </label>
          <div className="flex gap-2">
            <label className="flex min-w-0 flex-1 flex-col gap-1 text-[10px] text-tx3">
              {tr("IMAP 主机")}
              <Input
                value={masterForm.imap_host}
                onChange={(e) => setMasterForm({ ...masterForm, imap_host: e.target.value })}
              />
            </label>
            <label className="flex w-[90px] flex-col gap-1 text-[10px] text-tx3">
              {tr("端口")}
              <Input
                type="number"
                value={masterForm.imap_port}
                onChange={(e) => setMasterForm({ ...masterForm, imap_port: Number(e.target.value) || 993 })}
              />
            </label>
          </div>
        </div>
      </Dialog>

      {/* iCloud Prime 服务配置弹窗 */}
      <Dialog
        open={primeConfigOpen}
        onClose={() => !primeConfigSaving && setPrimeConfigOpen(false)}
        title={tr("配置 iCloud Prime 服务")}
        description={tr("接入自建 JamesZhaoY/icloud-prime 实例，支持本机 127.0.0.1:8081 或局域网/公网地址。")}
        width={440}
        footer={
          <>
            <Button size="sm" disabled={primeConfigSaving} onClick={() => setPrimeConfigOpen(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" disabled={primeConfigSaving} onClick={() => void doSavePrimeConfig()}>
              {primeConfigSaving ? tr("保存中…") : tr("保存并检测")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("服务地址")}
            <Input
              value={primeConfigForm.url}
              onChange={(e) => setPrimeConfigForm({ ...primeConfigForm, url: e.target.value })}
              placeholder="http://127.0.0.1:8081"
              className="font-mono"
            />
          </label>
          {primeConfigUrlChanged && canClearSavedPrimeToken && (
            <p className="rounded border border-amber/30 bg-amber/10 px-2 py-1 text-[10px] text-amber">
              {tr("已修改服务地址：为防止令牌外发，旧令牌不会被复用，请重新填写或点击下方清除原令牌。")}
            </p>
          )}
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            <span className="flex items-center justify-between gap-1">
              <span>{tr("API 访问令牌（可选，ICLOUD_PRIME_API_TOKEN）")}</span>
              {canClearSavedPrimeToken && (
                <button
                  type="button"
                  onClick={() =>
                    setPrimeConfigForm((f) => ({ ...f, clear_token: !f.clear_token, token: "" }))
                  }
                  className="text-[9.5px] text-accent hover:underline"
                >
                  {primeConfigForm.clear_token ? tr("撤销清除") : tr("清除")}
                </button>
              )}
            </span>
            <Input
              type="password"
              value={primeConfigForm.token}
              disabled={primeConfigForm.clear_token}
              onChange={(e) => setPrimeConfigForm({ ...primeConfigForm, token: e.target.value, clear_token: false })}
              placeholder={
                primeConfigForm.clear_token
                  ? tr("保存后将清除访问令牌")
                  : primeSettings.icloud_prime_token_unreadable
                    ? tr("已存密文无法解密，请重填或清除")
                    : primeSettings.icloud_prime_token_mismatch
                      ? tr("原令牌绑定其他地址，请重填或清除")
                      : primeSettings.has_icloud_prime_token && !primeConfigUrlChanged
                        ? tr("已保存（{0}），留空不变", primeSettings.masked_icloud_prime_token)
                        : tr("本机回环默认可留空")
              }
            />
          </label>
          <div className="pt-0.5 text-[10px] text-tx3">
            {tr("部署文档与源码：")}
            <a
              href={ICLOUD_PRIME_REPO_URL}
              target="_blank"
              rel="noreferrer noopener"
              className="ml-1 inline-flex items-center gap-0.5 font-mono text-accent hover:underline"
            >
              {ICLOUD_PRIME_REPO_URL}
              <ExternalLink size={10} strokeWidth={1.7} />
            </a>
          </div>
        </div>
      </Dialog>

      <TagManagerDialog
        open={tagManagerOpen}
        onClose={() => setTagManagerOpen(false)}
        tags={payload?.mail_tags ?? []}
        onChanged={load}
      />

      <AccountTagsDialog
        account={editingTagsAccount}
        allTags={payload?.mail_tags ?? []}
        onClose={() => setEditingTagsAccount(null)}
        onSaved={load}
      />

      <BatchTagsDialog
        open={batchTagsMode !== null}
        mode={batchTagsMode ?? "add"}
        emails={selectedEmails}
        allTags={payload?.mail_tags ?? []}
        onClose={() => setBatchTagsMode(null)}
        onSaved={async () => {
          setSelectedEmails([]);
          await load();
        }}
      />

      <SiteUsageDialog
        email={usageDetailEmail}
        onClose={() => setUsageDetailEmail("")}
        onChanged={load}
      />

      {confirmNode}
    </div>
  );
}

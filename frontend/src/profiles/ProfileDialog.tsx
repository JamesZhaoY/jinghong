import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Camera,
  Check,
  Chrome,
  Cookie,
  Copy,
  Download,
  Flame,
  Plus,
  Upload,
  X,
} from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Checkbox, Input, Pill, Segment, Select, Textarea } from "@/components/ui/primitives";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { ApiError } from "@/lib/api";
import { copyText } from "@/lib/format";
import { toast } from "@/stores/toast";
import {
  MAX_PROFILE_TAGS,
  cloneProfile,
  createProfile,
  detectCookieFormat,
  exportProfileCookies,
  importProfileCookies,
  normalizeProfileTags,
  updateProfile,
  type BrowserProfile,
  type BrowserProfileEngine,
  type BrowserProfileFingerprint,
  type BrowserProfileOs,
  type CookieExportFormat,
  type CookieExportResponse,
  type CookieImportFormat,
  type ProfileLinkOptions,
} from "./profilesApi";

const REGION_OPTIONS = [
  { value: "any", zh: "自动 / 任意区域", en: "Any / Auto" },
  { value: "us", zh: "美国 (US)", en: "United States (US)" },
  { value: "gb", zh: "英国 (GB)", en: "United Kingdom (GB)" },
  { value: "jp", zh: "日本 (JP)", en: "Japan (JP)" },
  { value: "sg", zh: "新加坡 (SG)", en: "Singapore (SG)" },
  { value: "hk", zh: "中国香港 (HK)", en: "Hong Kong (HK)" },
  { value: "tw", zh: "中国台湾 (TW)", en: "Taiwan (TW)" },
  { value: "de", zh: "德国 (DE)", en: "Germany (DE)" },
  { value: "ca", zh: "加拿大 (CA)", en: "Canada (CA)" },
  { value: "au", zh: "澳大利亚 (AU)", en: "Australia (AU)" },
] as const;

const LOCALE_PRESETS = ["en-US", "en-GB", "zh-CN", "zh-TW", "ja-JP", "de-DE", "fr-FR", "ko-KR"];
const TIMEZONE_PRESETS = [
  "UTC",
  "America/New_York",
  "America/Los_Angeles",
  "Europe/London",
  "Europe/Berlin",
  "Asia/Tokyo",
  "Asia/Singapore",
  "Asia/Hong_Kong",
  "Asia/Shanghai",
];

interface ProfileFormState {
  name: string;
  site: string;
  engine: BrowserProfileEngine;
  os: "" | BrowserProfileOs;
  proxy_region: string;
  proxy_id: string;
  mail_email: string;
  vault_entry_id: string;
  locale: string;
  timezone: string;
  tags: string[];
  notes: string;
  capture_from_session: boolean;
}

function initialFormState(profile: BrowserProfile | null, defaultSite = ""): ProfileFormState {
  if (!profile) {
    return {
      name: "",
      site: defaultSite,
      engine: "chrome",
      os: "windows",
      proxy_region: "any",
      proxy_id: "",
      mail_email: "",
      vault_entry_id: "",
      locale: "en-US",
      timezone: "UTC",
      tags: [],
      notes: "",
      capture_from_session: false,
    };
  }
  const fpOs = profile.fingerprint?.os;
  return {
    name: profile.name || "",
    site: profile.site || "",
    engine: profile.engine === "camoucat" ? "camoucat" : "chrome",
    os: fpOs === "windows" || fpOs === "macos" || fpOs === "linux" ? fpOs : "",
    proxy_region: profile.proxy_region || "any",
    proxy_id: profile.proxy_id || "",
    mail_email: profile.mail_email || "",
    vault_entry_id: profile.vault_entry_id || "",
    locale: profile.locale || "en-US",
    timezone: profile.timezone || "UTC",
    tags: Array.isArray(profile.tags) ? [...profile.tags] : [],
    notes: profile.notes || "",
    capture_from_session: false,
  };
}

export interface ProfileDialogProps {
  open: boolean;
  profile: BrowserProfile | null;
  defaultSite?: string;
  linkOptions: ProfileLinkOptions;
  onClose: () => void;
  onSaved: (profile: BrowserProfile) => void;
}

export function ProfileDialog({
  open,
  profile,
  defaultSite = "",
  linkOptions,
  onClose,
  onSaved,
}: ProfileDialogProps) {
  useLocaleKey();
  const isEdit = Boolean(profile?.id);
  const [form, setForm] = useState<ProfileFormState>(() => initialFormState(profile, defaultSite));
  const [tagDraft, setTagDraft] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (open) {
      setForm(initialFormState(profile, defaultSite));
      setTagDraft("");
    }
  }, [open, profile, defaultSite]);

  const proxySelectOptions = useMemo(() => {
    const base = [{ value: "", label: bilingual("不绑定固定代理（按区域自动分配）", "Unbound (use region / direct)") }];
    const items = linkOptions.proxies.map((p) => {
      const geo = [p.last_country, p.last_exit_ip].filter(Boolean).join(" · ");
      return {
        value: p.id,
        label: geo ? `${p.label || p.id} (${geo})` : `${p.label || p.id} [${p.protocol}]`,
      };
    });
    if (form.proxy_id && !items.some((i) => i.value === form.proxy_id)) {
      items.unshift({ value: form.proxy_id, label: `${form.proxy_id} (${bilingual("已绑定", "bound")})` });
    }
    return [...base, ...items];
  }, [linkOptions.proxies, form.proxy_id]);

  const mailSelectOptions = useMemo(() => {
    const base = [{ value: "", label: bilingual("不绑定邮箱", "No bound mailbox") }];
    const items = linkOptions.mailAccounts.map((m) => ({
      value: m.email,
      label: m.label ? `${m.email} · ${m.label}` : m.email,
    }));
    if (form.mail_email && !items.some((i) => i.value.toLowerCase() === form.mail_email.toLowerCase())) {
      items.unshift({ value: form.mail_email, label: form.mail_email });
    }
    return [...base, ...items];
  }, [linkOptions.mailAccounts, form.mail_email]);

  const vaultSelectOptions = useMemo(() => {
    const base = [{ value: "", label: bilingual("不绑定保险库凭据", "No bound credential") }];
    const items = linkOptions.vaultEntries.map((v) => {
      const parts = [v.site, v.label, v.account].filter(Boolean);
      return { value: v.id, label: parts.join(" · ") || v.id };
    });
    if (form.vault_entry_id && !items.some((i) => i.value === form.vault_entry_id)) {
      items.unshift({ value: form.vault_entry_id, label: `${form.vault_entry_id} (${bilingual("已绑定", "bound")})` });
    }
    return [...base, ...items];
  }, [linkOptions.vaultEntries, form.vault_entry_id]);

  const regionSelectOptions = useMemo(() => {
    const list = REGION_OPTIONS.map((r) => ({ value: r.value as string, label: bilingual(r.zh, r.en) }));
    if (form.proxy_region && !list.some((r) => r.value === form.proxy_region)) {
      list.push({ value: form.proxy_region, label: form.proxy_region.toUpperCase() });
    }
    return list;
  }, [form.proxy_region]);

  const addDraftTags = () => {
    if (!tagDraft.trim()) return;
    setForm((prev) => ({
      ...prev,
      tags: normalizeProfileTags([...prev.tags, ...normalizeProfileTags(tagDraft)]),
    }));
    setTagDraft("");
  };

  const removeTag = (tagToRemove: string) => {
    setForm((prev) => ({ ...prev, tags: prev.tags.filter((t) => t !== tagToRemove) }));
  };

  const handleSave = async () => {
    const cleanName = form.name.trim();
    if (!cleanName) {
      toast(bilingual("请填写环境名称", "Profile name is required"), true);
      return;
    }
    const mergedTags = tagDraft.trim()
      ? normalizeProfileTags([...form.tags, ...normalizeProfileTags(tagDraft)])
      : form.tags;

    const nextFingerprint: BrowserProfileFingerprint = {
      ...(profile?.fingerprint ?? {}),
    };
    if (form.os) {
      nextFingerprint.os = form.os;
    } else {
      delete nextFingerprint.os;
    }

    setSaving(true);
    try {
      let saved: BrowserProfile;
      if (isEdit && profile) {
        saved = await updateProfile(profile.id, {
          name: cleanName,
          site: form.site.trim(),
          engine: form.engine,
          proxy_region: form.proxy_region,
          proxy_id: form.proxy_id,
          mail_email: form.mail_email,
          vault_entry_id: form.vault_entry_id,
          locale: form.locale.trim() || "en-US",
          timezone: form.timezone.trim() || "UTC",
          tags: mergedTags,
          notes: form.notes.trim(),
          fingerprint: nextFingerprint,
        });
        toast(bilingual("环境档案已更新", "Profile updated"));
      } else {
        saved = await createProfile({
          name: cleanName,
          site: form.site.trim(),
          engine: form.engine,
          proxy_region: form.proxy_region,
          proxy_id: form.proxy_id,
          mail_email: form.mail_email,
          vault_entry_id: form.vault_entry_id,
          locale: form.locale.trim() || "en-US",
          timezone: form.timezone.trim() || "UTC",
          tags: mergedTags,
          notes: form.notes.trim(),
          fingerprint: Object.keys(nextFingerprint).length > 0 ? nextFingerprint : undefined,
          capture_from_session: form.capture_from_session,
        });
        toast(
          form.capture_from_session
            ? bilingual("已创建环境并抓取当前浏览器会话", "Profile created & captured from live browser")
            : bilingual("浏览器环境档案已创建", "Browser profile created")
        );
      }
      onSaved(saved);
      onClose();
    } catch (err) {
      toast(
        err instanceof ApiError ? err.detail : bilingual("保存失败，请重试", "Failed to save profile"),
        true
      );
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={saving ? undefined : onClose}
      width={620}
      title={isEdit ? bilingual("编辑浏览器环境", "Edit Browser Profile") : bilingual("新建浏览器环境", "New Browser Profile")}
      description={bilingual(
        "配置独立的浏览器内核、指纹系统、代理通道及关联账号资源，存储态在本地 0600 加密保管。",
        "Configure isolated engine, fingerprint, proxy binding, and linked resources. Session storage is encrypted at rest."
      )}
      footer={
        <>
          <Button variant="outline" disabled={saving} onClick={onClose}>
            {bilingual("取消", "Cancel")}
          </Button>
          <Button variant="primary" disabled={saving} onClick={() => void handleSave()}>
            {saving
              ? bilingual("保存中…", "Saving…")
              : isEdit
                ? bilingual("保存修改", "Save Changes")
                : bilingual("创建环境", "Create Profile")}
          </Button>
        </>
      }
    >
      <div className="space-y-3.5 text-[12px] text-tx2">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="space-y-1">
            <span className="text-[11px] font-medium text-tx">
              {bilingual("环境名称 *", "Profile Name *")}
            </span>
            <Input
              value={form.name}
              onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
              placeholder={bilingual("例如：GitHub 主号 · 美区 Chrome", "e.g. GitHub Main · US Chrome")}
              maxLength={120}
            />
          </label>
          <label className="space-y-1">
            <span className="text-[11px] font-medium text-tx">
              {bilingual("目标站点 / 域名", "Target Site / Domain")}
            </span>
            <Input
              value={form.site}
              onChange={(e) => setForm((prev) => ({ ...prev, site: e.target.value }))}
              placeholder="github.com"
              className="font-mono"
              maxLength={120}
            />
          </label>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <span className="text-[11px] font-medium text-tx">{bilingual("浏览器引擎", "Browser Engine")}</span>
            <div className="grid grid-cols-2 gap-1.5 rounded-[8px] border border-line bg-bg p-1">
              <button
                type="button"
                aria-pressed={form.engine === "chrome"}
                onClick={() => setForm((prev) => ({ ...prev, engine: "chrome" }))}
                className={`inline-flex h-[28px] items-center justify-center gap-1.5 rounded-md text-[11.5px] font-medium transition-colors ${
                  form.engine === "chrome"
                    ? "border border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                    : "text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                }`}
              >
                <Chrome size={13} strokeWidth={1.8} />
                Chrome
              </button>
              <button
                type="button"
                aria-pressed={form.engine === "camoucat"}
                onClick={() => setForm((prev) => ({ ...prev, engine: "camoucat" }))}
                className={`inline-flex h-[28px] items-center justify-center gap-1.5 rounded-md text-[11.5px] font-medium transition-colors ${
                  form.engine === "camoucat"
                    ? "border border-amber/35 bg-amber/15 text-amber"
                    : "text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                }`}
              >
                <Flame size={13} strokeWidth={1.8} />
                Camoucat
              </button>
            </div>
          </div>

          <div className="space-y-1">
            <span className="text-[11px] font-medium text-tx">{bilingual("系统指纹 (OS)", "OS Fingerprint")}</span>
            <Select
              ariaLabel={bilingual("系统指纹", "OS Fingerprint")}
              value={form.os}
              onChange={(v) => setForm((prev) => ({ ...prev, os: v as "" | BrowserProfileOs }))}
              options={[
                { value: "", label: bilingual("跟随引擎默认", "Follow engine default") },
                { value: "windows", label: "Windows (Win64)" },
                { value: "macos", label: "macOS (MacIntel)" },
                { value: "linux", label: "Linux (x86_64)" },
              ]}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <span className="text-[11px] font-medium text-tx">{bilingual("语言环境 (Locale)", "Locale")}</span>
            <Input
              list="jh-profile-locales"
              value={form.locale}
              onChange={(e) => setForm((prev) => ({ ...prev, locale: e.target.value }))}
              placeholder="en-US"
              className="font-mono"
            />
            <datalist id="jh-profile-locales">
              {LOCALE_PRESETS.map((loc) => (
                <option key={loc} value={loc} />
              ))}
            </datalist>
          </div>
          <div className="space-y-1">
            <span className="text-[11px] font-medium text-tx">{bilingual("时区 (Timezone)", "Timezone")}</span>
            <Input
              list="jh-profile-timezones"
              value={form.timezone}
              onChange={(e) => setForm((prev) => ({ ...prev, timezone: e.target.value }))}
              placeholder="America/New_York"
              className="font-mono"
            />
            <datalist id="jh-profile-timezones">
              {TIMEZONE_PRESETS.map((tz) => (
                <option key={tz} value={tz} />
              ))}
            </datalist>
          </div>
        </div>

        <div className="space-y-2.5 rounded-[10px] border border-line bg-panel2/40 p-3">
          <div className="text-[11px] font-semibold text-tx">
            {bilingual("资源绑定（可选）", "Linked Resources (Optional)")}
          </div>
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <div className="space-y-1">
              <span className="text-[10.5px] text-tx3">{bilingual("代理区域", "Proxy Region")}</span>
              <Select
                ariaLabel={bilingual("代理区域", "Proxy Region")}
                value={form.proxy_region}
                onChange={(v) => setForm((prev) => ({ ...prev, proxy_region: v }))}
                options={regionSelectOptions}
              />
            </div>
            <div className="space-y-1">
              <span className="text-[10.5px] text-tx3">{bilingual("绑定固定代理", "Bound Proxy")}</span>
              <Select
                ariaLabel={bilingual("绑定固定代理", "Bound Proxy")}
                searchable
                value={form.proxy_id}
                onChange={(v) => setForm((prev) => ({ ...prev, proxy_id: v }))}
                options={proxySelectOptions}
              />
            </div>
            <div className="space-y-1">
              <span className="text-[10.5px] text-tx3">{bilingual("绑定邮箱账号", "Bound Mailbox")}</span>
              <Select
                ariaLabel={bilingual("绑定邮箱账号", "Bound Mailbox")}
                searchable
                mono
                value={form.mail_email}
                onChange={(v) => setForm((prev) => ({ ...prev, mail_email: v }))}
                options={mailSelectOptions}
              />
            </div>
            <div className="space-y-1">
              <span className="text-[10.5px] text-tx3">{bilingual("绑定保险库凭据", "Bound Vault Entry")}</span>
              <Select
                ariaLabel={bilingual("绑定保险库凭据", "Bound Vault Entry")}
                searchable
                value={form.vault_entry_id}
                onChange={(v) => setForm((prev) => ({ ...prev, vault_entry_id: v }))}
                options={vaultSelectOptions}
              />
            </div>
          </div>
        </div>

        <div className="space-y-1.5">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-medium text-tx">
              {bilingual("标签", "Tags")} ({form.tags.length}/{MAX_PROFILE_TAGS})
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            <Input
              value={tagDraft}
              onChange={(e) => setTagDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === ",") {
                  e.preventDefault();
                  addDraftTags();
                }
              }}
              placeholder={bilingual("输入标签后按回车添加（逗号可分隔多个）", "Type tag & press Enter (comma-separated)")}
              disabled={form.tags.length >= MAX_PROFILE_TAGS}
            />
            <Button
              size="md"
              variant="outline"
              disabled={!tagDraft.trim() || form.tags.length >= MAX_PROFILE_TAGS}
              onClick={addDraftTags}
            >
              <Plus size={12} strokeWidth={1.9} />
              {bilingual("添加", "Add")}
            </Button>
          </div>
          {form.tags.length > 0 && (
            <div className="flex flex-wrap gap-1.5 pt-0.5">
              {form.tags.map((tag) => (
                <span
                  key={tag}
                  className="inline-flex h-[22px] items-center gap-1 rounded-md border border-accent/25 bg-accent/10 px-2 text-[10.5px] font-medium text-accent"
                >
                  <span>#{tag}</span>
                  <button
                    type="button"
                    aria-label={bilingual(`移除标签 ${tag}`, `Remove tag ${tag}`)}
                    onClick={() => removeTag(tag)}
                    className="rounded hover:bg-accent/20"
                  >
                    <X size={11} strokeWidth={2} />
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>

        <label className="block space-y-1">
          <span className="text-[11px] font-medium text-tx">{bilingual("备注", "Notes")}</span>
          <Textarea
            rows={2}
            value={form.notes}
            onChange={(e) => setForm((prev) => ({ ...prev, notes: e.target.value }))}
            placeholder={bilingual("记录账号用途、风控注意事项或代理说明…", "Notes on account purpose, anti-bot quirks, or proxy…")}
            maxLength={1000}
          />
        </label>

        {!isEdit && (
          <div
            onClick={() => setForm((prev) => ({ ...prev, capture_from_session: !prev.capture_from_session }))}
            className="flex cursor-pointer items-center gap-2.5 rounded-[9px] border border-line bg-panel2/50 px-3 py-2.5 hover:border-[var(--jh-brand-line)]"
          >
            <Checkbox
              checked={form.capture_from_session}
              onChange={(checked) => setForm((prev) => ({ ...prev, capture_from_session: checked }))}
              label={bilingual("从当前实时浏览器抓取会话", "Capture from live browser")}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-tx">
                <Camera size={13} strokeWidth={1.8} className="text-accent" />
                {bilingual("创建时立即抓取当前实时浏览器会话与指纹", "Capture live browser session & fingerprint on create")}
              </div>
              <p className="text-[10.5px] text-tx3">
                {bilingual(
                  "自动导出默认实时浏览器中的 Cookies、Storage 和当前域名。",
                  "Exports cookies, localStorage, and current domain from the active live browser."
                )}
              </p>
            </div>
          </div>
        )}
      </div>
    </Dialog>
  );
}

export interface ProfileCookiesDialogProps {
  open: boolean;
  profile: BrowserProfile | null;
  onClose: () => void;
  onUpdated: (profile: BrowserProfile) => void;
}

export function ProfileCookiesDialog({
  open,
  profile,
  onClose,
  onUpdated,
}: ProfileCookiesDialogProps) {
  useLocaleKey();
  const [tab, setTab] = useState<"import" | "export">("import");
  const [rawContent, setRawContent] = useState("");
  const [importFmt, setImportFmt] = useState<CookieImportFormat>("auto");
  const [mergeMode, setMergeMode] = useState<"merge" | "replace">("merge");
  const [importing, setImporting] = useState(false);

  const [exportFmt, setExportFmt] = useState<CookieExportFormat>("json");
  const [exporting, setExporting] = useState(false);
  const [exportData, setExportData] = useState<CookieExportResponse | null>(null);
  const [copied, setCopied] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setTab("import");
      setRawContent("");
      setImportFmt("auto");
      setMergeMode("merge");
      setExportFmt("json");
      setExportData(null);
      setCopied(false);
    }
  }, [open, profile?.id]);

  const detected = useMemo(() => detectCookieFormat(rawContent), [rawContent]);

  const handleFileLoad = (file: File | undefined) => {
    if (!file) return;
    if (file.size > 4 * 1024 * 1024) {
      toast(bilingual("文件超过 4MB 上限", "File exceeds 4MB limit"), true);
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setRawContent(String(reader.result ?? ""));
    };
    reader.readAsText(file);
  };

  const handleImport = async () => {
    if (!profile) return;
    if (!rawContent.trim()) {
      toast(bilingual("请粘贴或上传 Cookie 内容", "Paste or load cookies first"), true);
      return;
    }
    setImporting(true);
    try {
      const res = await importProfileCookies(profile.id, {
        content: rawContent,
        format: importFmt,
        merge: mergeMode === "merge",
      });
      toast(
        bilingual(
          `成功导入 ${res.imported_count} 条 Cookie（当前共 ${res.profile.cookie_count} 条）`,
          `Imported ${res.imported_count} cookies (${res.profile.cookie_count} total)`
        )
      );
      onUpdated(res.profile);
      setRawContent("");
    } catch (err) {
      toast(
        err instanceof ApiError ? err.detail : bilingual("Cookie 导入失败", "Failed to import cookies"),
        true
      );
    } finally {
      setImporting(false);
    }
  };

  const handleExportFetch = async (fmtOverride?: CookieExportFormat) => {
    if (!profile) return;
    const fmt = fmtOverride ?? exportFmt;
    setExporting(true);
    setCopied(false);
    try {
      const res = await exportProfileCookies(profile.id, fmt);
      setExportData(res);
    } catch (err) {
      toast(
        err instanceof ApiError ? err.detail : bilingual("Cookie 导出失败", "Failed to export cookies"),
        true
      );
    } finally {
      setExporting(false);
    }
  };

  const handleCopyExport = async () => {
    if (!exportData?.content) return;
    const ok = await copyText(exportData.content);
    if (ok) {
      setCopied(true);
      toast(bilingual("已复制 Cookie 内容", "Cookies copied to clipboard"));
      window.setTimeout(() => setCopied(false), 1800);
    } else {
      toast(bilingual("复制失败，请检查剪贴板权限", "Copy failed"), true);
    }
  };

  const handleDownloadExport = () => {
    if (!exportData) return;
    const mime = exportData.format === "netscape" ? "text/plain;charset=utf-8" : "application/json;charset=utf-8";
    const blob = new Blob([exportData.content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = exportData.filename || `${profile?.id || "profile"}_cookies.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  return (
    <Dialog
      open={open && Boolean(profile)}
      onClose={onClose}
      width={650}
      title={bilingual(
        `Cookies 导入 / 导出 · ${profile?.name || ""}`,
        `Import / Export Cookies · ${profile?.name || ""}`
      )}
      description={bilingual(
        `当前档案包含 ${profile?.cookie_count ?? 0} 条 Cookie、${profile?.origin_count ?? 0} 个 Origin。支持 Playwright JSON、EditThisCookie JSON 与 Netscape cookies.txt。`,
        `Current profile holds ${profile?.cookie_count ?? 0} cookies and ${profile?.origin_count ?? 0} origins. Supports Playwright JSON, EditThisCookie JSON, and Netscape cookies.txt.`
      )}
      footer={
        tab === "import" ? (
          <>
            <Button variant="outline" onClick={onClose}>
              {bilingual("关闭", "Close")}
            </Button>
            <Button variant="primary" disabled={importing || !rawContent.trim()} onClick={() => void handleImport()}>
              <Upload size={12} strokeWidth={1.8} />
              {importing ? bilingual("导入中…", "Importing…") : bilingual("确认导入", "Import Cookies")}
            </Button>
          </>
        ) : (
          <Button variant="outline" onClick={onClose}>
            {bilingual("关闭", "Close")}
          </Button>
        )
      }
    >
      <div className="space-y-3 text-[12px] text-tx2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Segment
            value={tab}
            onChange={(v) => setTab(v)}
            options={[
              { value: "import" as const, label: bilingual("导入 Cookies", "Import Cookies") },
              { value: "export" as const, label: bilingual("导出 Cookies", "Export Cookies") },
            ]}
          />
          {profile && (
            <Pill tone="accent">
              <Cookie size={11} strokeWidth={1.8} />
              {profile.cookie_count} cookies
            </Pill>
          )}
        </div>

        {tab === "import" ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Select
                size="sm"
                className="w-[180px]"
                ariaLabel={bilingual("导入格式", "Import format")}
                value={importFmt}
                onChange={(v) => setImportFmt(v as CookieImportFormat)}
                options={[
                  { value: "auto", label: bilingual("自动识别格式", "Auto-detect format") },
                  { value: "json", label: "JSON (Playwright / ETC)" },
                  { value: "netscape", label: "Netscape cookies.txt" },
                ]}
              />
              <Segment
                value={mergeMode}
                onChange={(v) => setMergeMode(v)}
                options={[
                  { value: "merge" as const, label: bilingual("合并去重", "Merge & dedup") },
                  { value: "replace" as const, label: bilingual("覆盖替换", "Replace all") },
                ]}
              />
              <span className="flex-1" />
              <input
                ref={fileInputRef}
                type="file"
                accept=".json,.txt,text/plain,application/json"
                className="hidden"
                onChange={(e) => {
                  handleFileLoad(e.target.files?.[0]);
                  e.target.value = "";
                }}
              />
              <Button size="sm" variant="outline" onClick={() => fileInputRef.current?.click()}>
                <Upload size={12} strokeWidth={1.8} />
                {bilingual("选择文件", "Load File")}
              </Button>
            </div>

            <div className="space-y-1">
              <div className="flex items-center justify-between text-[10.5px] text-tx3">
                <span>{bilingual("粘贴 JSON 或 Netscape cookies.txt 内容", "Paste JSON or Netscape cookies.txt")}</span>
                {detected !== "empty" && (
                  <span className="font-mono text-accent">
                    {detected === "json"
                      ? bilingual("检测到 JSON", "Detected JSON")
                      : bilingual("检测到 Netscape 文本", "Detected Netscape text")}
                  </span>
                )}
              </div>
              <Textarea
                rows={9}
                value={rawContent}
                onChange={(e) => setRawContent(e.target.value)}
                className="font-mono text-[11px]"
                placeholder={`[{"name":"session_id","value":"...","domain":".example.com","path":"/"}]\n\n#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1799999999\tsid\tvalue`}
              />
            </div>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Segment
                value={exportFmt}
                onChange={(v) => {
                  setExportFmt(v);
                  setExportData(null);
                }}
                options={[
                  { value: "json" as const, label: "Storage State JSON" },
                  { value: "cookies_json" as const, label: "Cookie Array JSON" },
                  { value: "netscape" as const, label: "Netscape cookies.txt" },
                ]}
              />
              <span className="flex-1" />
              <Button size="sm" variant="primary" disabled={exporting} onClick={() => void handleExportFetch()}>
                <Download size={12} strokeWidth={1.8} />
                {exporting ? bilingual("解密导出中…", "Exporting…") : bilingual("生成导出内容", "Generate Export")}
              </Button>
            </div>

            <div className="flex items-start gap-2 rounded-lg border border-amber/30 bg-amber/10 px-3 py-2 text-[11px] text-amber">
              <AlertTriangle size={14} strokeWidth={1.8} className="mt-0.5 shrink-0" />
              <span>
                {bilingual(
                  "导出结果包含明文登录 Cookie，本次操作将记入审计日志，请妥善保管切勿外泄。",
                  "Exported data contains live session cookies. This action is audited — store securely."
                )}
              </span>
            </div>

            {exportData && (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                  <span className="font-mono text-tx3">
                    {exportData.filename} · {exportData.cookie_count} cookies
                  </span>
                  <div className="flex items-center gap-1.5">
                    <Button size="sm" variant="outline" onClick={() => void handleCopyExport()}>
                      {copied ? <Check size={12} strokeWidth={2} className="text-teal" /> : <Copy size={12} strokeWidth={1.8} />}
                      {copied ? bilingual("已复制", "Copied") : bilingual("复制", "Copy")}
                    </Button>
                    <Button size="sm" variant="primary" onClick={handleDownloadExport}>
                      <Download size={12} strokeWidth={1.8} />
                      {bilingual("下载文件", "Download")}
                    </Button>
                  </div>
                </div>
                <Textarea
                  readOnly
                  rows={9}
                  value={exportData.content}
                  className="font-mono text-[11px]"
                />
              </div>
            )}
          </div>
        )}
      </div>
    </Dialog>
  );
}

export interface ProfileCloneDialogProps {
  open: boolean;
  profile: BrowserProfile | null;
  onClose: () => void;
  onCloned: (profile: BrowserProfile) => void;
}

export function ProfileCloneDialog({ open, profile, onClose, onCloned }: ProfileCloneDialogProps) {
  useLocaleKey();
  const [name, setName] = useState("");
  const [includeCookies, setIncludeCookies] = useState(true);
  const [cloning, setCloning] = useState(false);

  useEffect(() => {
    if (open && profile) {
      setName(`${profile.name} (Copy)`);
      setIncludeCookies(true);
    }
  }, [open, profile]);

  const handleClone = async () => {
    if (!profile) return;
    setCloning(true);
    try {
      const cloned = await cloneProfile(profile.id, {
        name: name.trim(),
        include_cookies: includeCookies,
      });
      toast(bilingual(`已克隆环境「${cloned.name}」`, `Cloned profile "${cloned.name}"`));
      onCloned(cloned);
      onClose();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : bilingual("克隆失败", "Clone failed"), true);
    } finally {
      setCloning(false);
    }
  };

  return (
    <Dialog
      open={open && Boolean(profile)}
      onClose={cloning ? undefined : onClose}
      width={440}
      title={bilingual("克隆浏览器环境", "Clone Browser Profile")}
      description={bilingual(
        "复制引擎、指纹、区域、标签和关联配置生成新环境档案。",
        "Creates a new profile preserving engine, fingerprint, locale, timezone, tags, and bindings."
      )}
      footer={
        <>
          <Button variant="outline" disabled={cloning} onClick={onClose}>
            {bilingual("取消", "Cancel")}
          </Button>
          <Button variant="primary" disabled={cloning} onClick={() => void handleClone()}>
            {cloning ? bilingual("克隆中…", "Cloning…") : bilingual("确认克隆", "Clone")}
          </Button>
        </>
      }
    >
      <div className="space-y-3 text-[12px] text-tx2">
        <label className="block space-y-1">
          <span className="text-[11px] font-medium text-tx">{bilingual("新环境名称", "New Profile Name")}</span>
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={profile ? `${profile.name} (Copy)` : ""}
            maxLength={120}
          />
        </label>
        <div
          onClick={() => setIncludeCookies((v) => !v)}
          className="flex cursor-pointer items-center gap-2 rounded-lg border border-line bg-panel2/40 px-3 py-2"
        >
          <Checkbox
            checked={includeCookies}
            onChange={setIncludeCookies}
            label={bilingual("同时复制 Cookies 与登录态", "Include cookies & storage state")}
          />
          <span className="text-[11.5px] text-tx">
            {bilingual(
              `同时复制 Cookies 与存储态（${profile?.cookie_count ?? 0} 条）`,
              `Include cookies & storage state (${profile?.cookie_count ?? 0})`
            )}
          </span>
        </div>
      </div>
    </Dialog>
  );
}

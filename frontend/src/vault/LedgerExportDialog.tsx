import { useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Copy,
  Download,
  Eye,
  EyeOff,
  Lock,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { bilingual, useLocale, useLocaleKey } from "@/i18n/locale";
import { ApiError } from "@/lib/api";
import { copyText } from "@/lib/format";
import { toast } from "@/stores/toast";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Checkbox, Input, Pill, Segment } from "@/components/ui/primitives";
import {
  ALLOWED_EXPORT_FIELDS,
  DEFAULT_EXPORT_TEMPLATES,
  DEFAULT_FIELD_SPECS,
  MAX_LEDGER_TEMPLATE_LEN,
  previewLedgerExport,
  runLedgerExport,
  SECRET_EXPORT_FIELDS,
  templateUsesSecrets,
  triggerTextFileDownload,
  validateTemplateClient,
  type LedgerExportFormat,
  type LedgerExportPreviewResponse,
  type LedgerExportTemplatePreset,
  type LedgerFieldSpec,
} from "./assetLedgerApi";

export interface LedgerExportDialogProps {
  open: boolean;
  onClose: () => void;
  selectedAssetKeys: string[];
  totalFilteredCount: number;
  filters: {
    site?: string;
    status?: string;
    q?: string;
    has_profile?: boolean | null;
    has_totp?: boolean | null;
  };
  templates?: LedgerExportTemplatePreset[];
  allowedFields?: string[];
  secretFields?: string[];
  fieldSpecs?: LedgerFieldSpec[];
  requiresPasswordForSecrets?: boolean;
}

export function LedgerExportDialog({
  open,
  onClose,
  selectedAssetKeys,
  totalFilteredCount,
  filters,
  templates = DEFAULT_EXPORT_TEMPLATES,
  allowedFields = [...ALLOWED_EXPORT_FIELDS],
  secretFields = [...SECRET_EXPORT_FIELDS],
  fieldSpecs = DEFAULT_FIELD_SPECS,
  requiresPasswordForSecrets = true,
}: LedgerExportDialogProps) {
  useLocaleKey();
  const locale = useLocale();

  const [template, setTemplate] = useState<string>(
    templates[0]?.template || "{{email}}----{{password}}"
  );
  const [format, setFormat] = useState<LedgerExportFormat>(templates[0]?.format || "text");
  const [includeHeader, setIncludeHeader] = useState(false);
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);

  const [preview, setPreview] = useState<LedgerExportPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState("");

  const [exportBusy, setExportBusy] = useState<"copy" | "download" | null>(null);
  const [exportError, setExportError] = useState("");
  const [copiedDone, setCopiedDone] = useState(false);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const copiedTimerRef = useRef<number | null>(null);

  const validation = useMemo(
    () => validateTemplateClient(template, allowedFields),
    [template, allowedFields]
  );
  const usesSecrets = useMemo(
    () => templateUsesSecrets(validation.fields, secretFields),
    [validation.fields, secretFields]
  );

  const nonSecretSpecs = useMemo(
    () => fieldSpecs.filter((s) => !s.secret),
    [fieldSpecs]
  );
  const secretSpecs = useMemo(
    () => fieldSpecs.filter((s) => s.secret),
    [fieldSpecs]
  );

  // Reset sensitive inputs & transient errors when dialog opens/closes
  useEffect(() => {
    if (!open) {
      setPassword("");
      setShowPassword(false);
      setExportError("");
      setCopiedDone(false);
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
        copiedTimerRef.current = null;
      }
    }
  }, [open]);

  // Cleanup timer on unmount
  useEffect(() => {
    return () => {
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
      }
    };
  }, []);

  // Debounced live masked preview
  useEffect(() => {
    if (!open) return;
    if (!validation.valid) {
      setPreview(null);
      setPreviewLoading(false);
      setPreviewError(validation.error);
      return;
    }

    const controller = new AbortController();
    setPreviewLoading(true);
    setPreviewError("");

    const timer = window.setTimeout(() => {
      previewLedgerExport(
        {
          asset_keys: selectedAssetKeys.length > 0 ? selectedAssetKeys : undefined,
          site: filters.site,
          status: filters.status,
          q: filters.q,
          has_profile: filters.has_profile,
          has_totp: filters.has_totp,
          template,
          format,
          include_header: includeHeader,
        },
        controller.signal
      )
        .then((res) => {
          if (controller.signal.aborted) return;
          setPreview(res);
          setPreviewError("");
        })
        .catch((err) => {
          if (controller.signal.aborted) return;
          if (err instanceof DOMException && err.name === "AbortError") return;
          setPreview(null);
          setPreviewError(
            err instanceof ApiError
              ? err.detail
              : err instanceof Error
                ? err.message
                : bilingual("脱敏预览加载失败", "Failed to load masked preview")
          );
        })
        .finally(() => {
          if (!controller.signal.aborted) setPreviewLoading(false);
        });
    }, 240);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [
    open,
    template,
    format,
    includeHeader,
    selectedAssetKeys,
    filters.site,
    filters.status,
    filters.q,
    filters.has_profile,
    filters.has_totp,
    validation.valid,
    validation.error,
  ]);

  const insertToken = (fieldName: string) => {
    const token = `{{${fieldName}}}`;
    const el = inputRef.current;
    setExportError("");
    if (el && typeof el.selectionStart === "number" && typeof el.selectionEnd === "number") {
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const next = template.slice(0, start) + token + template.slice(end);
      setTemplate(next);
      window.requestAnimationFrame(() => {
        if (!inputRef.current) return;
        const pos = start + token.length;
        inputRef.current.focus();
        inputRef.current.setSelectionRange(pos, pos);
      });
      return;
    }
    const sep = template.trim() && !template.endsWith("-") && !template.endsWith(",") && !template.endsWith("\t")
      ? "----"
      : "";
    setTemplate((prev) => `${prev}${sep}${token}`);
  };

  const insertDelimiter = (delim: string) => {
    const el = inputRef.current;
    if (el && typeof el.selectionStart === "number" && typeof el.selectionEnd === "number") {
      const start = el.selectionStart;
      const end = el.selectionEnd;
      setTemplate(template.slice(0, start) + delim + template.slice(end));
      window.requestAnimationFrame(() => {
        if (!inputRef.current) return;
        const pos = start + delim.length;
        inputRef.current.focus();
        inputRef.current.setSelectionRange(pos, pos);
      });
      return;
    }
    setTemplate((prev) => prev + delim);
  };

  const applyPreset = (preset: LedgerExportTemplatePreset) => {
    setTemplate(preset.template);
    setFormat(preset.format);
    if (preset.format === "csv") setIncludeHeader(true);
    setExportError("");
  };

  const executeExport = async (mode: "copy" | "download") => {
    if (!validation.valid) {
      setExportError(validation.error);
      return;
    }
    if (usesSecrets && requiresPasswordForSecrets && !password.trim()) {
      setExportError(
        bilingual(
          "当前模板包含敏感字段，请先输入管理员密码完成二次验证",
          "This template includes secret fields. Please enter the admin password to confirm."
        )
      );
      return;
    }

    setExportBusy(mode);
    setExportError("");
    try {
      const res = await runLedgerExport({
        asset_keys: selectedAssetKeys.length > 0 ? selectedAssetKeys : undefined,
        site: filters.site,
        status: filters.status,
        q: filters.q,
        has_profile: filters.has_profile,
        has_totp: filters.has_totp,
        template,
        format,
        include_header: includeHeader,
        password: usesSecrets ? password : undefined,
      });

      if (mode === "copy") {
        const ok = await copyText(res.content);
        if (!ok) {
          toast(
            bilingual("复制失败，请检查浏览器剪贴板权限", "Copy failed. Check clipboard permissions."),
            true
          );
          return;
        }
        setCopiedDone(true);
        if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
        copiedTimerRef.current = window.setTimeout(() => {
          copiedTimerRef.current = null;
          setCopiedDone(false);
        }, 2200);
        toast(
          bilingual(
            `已复制 ${res.count} 条账号资产导出结果`,
            `Copied ${res.count} exported account record(s)`
          )
        );
      } else {
        triggerTextFileDownload(res.filename, res.content, res.media_type);
        toast(
          bilingual(
            `已下载 ${res.filename}（共 ${res.count} 条）`,
            `Downloaded ${res.filename} (${res.count} record(s))`
          )
        );
      }
      setPassword("");
    } catch (err) {
      const detail =
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : bilingual("导出失败", "Export failed");
      setExportError(detail);
      toast(detail, true);
    } finally {
      setExportBusy(null);
    }
  };

  const scopeCount = selectedAssetKeys.length > 0 ? selectedAssetKeys.length : totalFilteredCount;

  return (
    <Dialog
      open={open}
      onClose={onClose}
      width={680}
      title={bilingual("自定义模板导出账号资产", "Export Account Assets with Custom Template")}
      description={bilingual(
        "按自定义占位符模板批量导出账号台账，支持 TXT / CSV / JSONL 格式与脱敏实时预览。",
        "Export correlated account assets using whitelisted placeholders in TXT, CSV, or JSONL format with live masked preview."
      )}
      footer={
        <>
          <Button variant="outline" onClick={onClose} disabled={exportBusy !== null}>
            {bilingual("取消", "Cancel")}
          </Button>
          <Button
            variant="outline"
            disabled={!validation.valid || exportBusy !== null || scopeCount === 0}
            onClick={() => void executeExport("copy")}
          >
            {copiedDone ? <Check size={13} strokeWidth={2} /> : <Copy size={13} strokeWidth={1.7} />}
            {copiedDone
              ? bilingual("已复制", "Copied")
              : exportBusy === "copy"
                ? bilingual("导出中…", "Exporting…")
                : bilingual("复制结果", "Copy Result")}
          </Button>
          <Button
            variant="primary"
            disabled={!validation.valid || exportBusy !== null || scopeCount === 0}
            onClick={() => void executeExport("download")}
          >
            <Download size={13} strokeWidth={1.8} />
            {exportBusy === "download"
              ? bilingual("生成中…", "Generating…")
              : bilingual("下载文件", "Download File")}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-3.5">
        {/* Export scope summary */}
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-[9px] border border-[var(--jh-line)] bg-[var(--jh-sidebar)]/65 px-3 py-2 text-[11.5px]">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-tx">
              {selectedAssetKeys.length > 0
                ? bilingual(
                    `导出范围：已勾选 ${selectedAssetKeys.length} 条账号资产`,
                    `Scope: ${selectedAssetKeys.length} selected account asset(s)`
                  )
                : bilingual(
                    `导出范围：当前筛选结果（共 ${totalFilteredCount} 条）`,
                    `Scope: Current filtered view (${totalFilteredCount} asset(s))`
                  )}
            </span>
            {filters.site && <Pill tone="accent">{filters.site}</Pill>}
          </div>
          {usesSecrets ? (
            <Pill tone="warn">
              <Lock size={10.5} strokeWidth={2} />
              {bilingual("含敏感凭据字段", "Contains Secrets")}
            </Pill>
          ) : (
            <Pill tone="ok">
              <ShieldCheck size={10.5} strokeWidth={2} />
              {bilingual("仅非敏感元数据", "Metadata Only")}
            </Pill>
          )}
        </div>

        {/* Preset templates */}
        <div className="flex flex-col gap-1.5">
          <span className="text-[11px] font-medium text-tx2">
            {bilingual("快捷预设模板", "Preset Templates")}
          </span>
          <div className="flex flex-wrap gap-1.5">
            {templates.map((preset) => {
              const active = template === preset.template && format === preset.format;
              return (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => applyPreset(preset)}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11px] transition-colors ${
                    active
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-medium text-[var(--jh-brand)]"
                      : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
                  }`}
                >
                  <Sparkles size={11} strokeWidth={1.7} />
                  <span>{locale === "en" ? preset.name_en : preset.name}</span>
                </button>
              );
            })}
          </div>
        </div>

        {/* Editable template input */}
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2">
            <label htmlFor="ledger-export-template-input" className="text-[11px] font-medium text-tx2">
              {bilingual("模板表达式", "Template Expression")}
            </label>
            <div className="flex items-center gap-1.5 text-[10px] text-tx3">
              <button
                type="button"
                onClick={() => insertDelimiter("----")}
                className="rounded border border-[var(--jh-line)] px-1.5 py-0.5 font-mono hover:border-[var(--jh-brand-line)] hover:text-tx"
              >
                + ----
              </button>
              <button
                type="button"
                onClick={() => insertDelimiter("\t")}
                className="rounded border border-[var(--jh-line)] px-1.5 py-0.5 font-mono hover:border-[var(--jh-brand-line)] hover:text-tx"
              >
                + Tab
              </button>
              <button
                type="button"
                onClick={() => insertDelimiter(",")}
                className="rounded border border-[var(--jh-line)] px-1.5 py-0.5 font-mono hover:border-[var(--jh-brand-line)] hover:text-tx"
              >
                + ,
              </button>
              <span className="font-mono tabular-nums">
                {template.length}/{MAX_LEDGER_TEMPLATE_LEN}
              </span>
            </div>
          </div>
          <input
            id="ledger-export-template-input"
            ref={inputRef}
            value={template}
            onChange={(e) => {
              setTemplate(e.target.value);
              setExportError("");
            }}
            placeholder="{{email}}----{{password}}"
            className="h-[30px] max-sm:h-9 w-full min-w-0 rounded-[7px] border border-[var(--jh-line-strong)] bg-[var(--jh-canvas)] px-2.5 font-mono text-[11.5px] text-tx outline-none transition-[border-color,box-shadow] placeholder:text-tx3 hover:border-[var(--jh-brand-line)] focus:border-[var(--jh-brand-line)] focus:shadow-[0_0_0_3px_var(--jh-brand-soft)] disabled:cursor-not-allowed disabled:opacity-50"
          />
          {!validation.valid && (
            <p className="text-[11px] text-danger">{validation.error}</p>
          )}
        </div>

        {/* Clickable field chips */}
        <div className="flex flex-col gap-2 rounded-[9px] border border-[var(--jh-line)] bg-[var(--jh-sidebar)]/40 p-2.5">
          <div className="flex flex-col gap-1">
            <span className="text-[10px] font-medium uppercase tracking-[.04em] text-tx3">
              {bilingual("非敏感字段（点击插入）", "Non-Secret Fields (Click to Insert)")}
            </span>
            <div className="flex flex-wrap gap-1">
              {nonSecretSpecs.map((spec) => (
                <button
                  key={spec.field}
                  type="button"
                  onClick={() => insertToken(spec.field)}
                  title={locale === "en" ? spec.label_en : spec.label}
                  className="inline-flex items-center gap-1 rounded border border-[var(--jh-line)] bg-[var(--jh-canvas)] px-1.5 py-0.5 font-mono text-[10.5px] text-tx2 transition-colors hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-brand-soft)] hover:text-[var(--jh-brand)]"
                >
                  <span>+ {`{{${spec.field}}}`}</span>
                </button>
              ))}
            </div>
          </div>

          <div className="flex flex-col gap-1 border-t border-[var(--jh-line)] pt-2">
            <span className="text-[10px] font-medium uppercase tracking-[.04em] text-amber">
              {bilingual("敏感凭据字段（需管理员密码二次验证）", "Secret Fields (Requires Admin Password)")}
            </span>
            <div className="flex flex-wrap gap-1">
              {secretSpecs.map((spec) => (
                <button
                  key={spec.field}
                  type="button"
                  onClick={() => insertToken(spec.field)}
                  title={locale === "en" ? spec.label_en : spec.label}
                  className="inline-flex items-center gap-1 rounded border border-amber/30 bg-amber/8 px-1.5 py-0.5 font-mono text-[10.5px] text-amber transition-colors hover:border-amber/60 hover:bg-amber/15"
                >
                  <Lock size={9.5} strokeWidth={2} />
                  <span>+ {`{{${spec.field}}}`}</span>
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* Format toggle + header option */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <span className="text-[11px] font-medium text-tx2">
              {bilingual("输出格式", "Output Format")}
            </span>
            <Segment<LedgerExportFormat>
              value={format}
              onChange={(v) => {
                setFormat(v);
                if (v === "csv") setIncludeHeader(true);
              }}
              options={[
                { value: "text", label: "TXT" },
                { value: "csv", label: "CSV" },
                { value: "jsonl", label: "JSONL" },
              ]}
            />
          </div>

          {format !== "jsonl" && (
            <label className="inline-flex cursor-pointer items-center gap-2 text-[11.5px] text-tx2 select-none">
              <Checkbox
                checked={includeHeader}
                onChange={setIncludeHeader}
                label={bilingual("包含表头", "Include Header")}
              />
              <span>
                {format === "csv"
                  ? bilingual("包含 CSV 表头（自动防公式注入）", "Include CSV header (formula-injection safe)")
                  : bilingual("首行输出字段名表头", "Include header row")}
              </span>
            </label>
          )}
        </div>

        {/* Live masked preview */}
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] font-medium text-tx2">
              {bilingual("脱敏实时预览", "Live Masked Preview")}
            </span>
            <span className="font-mono text-[10px] text-tx3">
              {previewLoading
                ? bilingual("刷新预览中…", "Refreshing preview…")
                : preview
                  ? bilingual(
                      `展示 ${preview.count} / 共 ${preview.total_matched} 条 · 敏感字段已脱敏`,
                      `Showing ${preview.count} / ${preview.total_matched} · Secrets masked`
                    )
                  : "—"}
            </span>
          </div>
          <div className="overflow-hidden rounded-[9px] border border-[var(--jh-line)] bg-[var(--jh-canvas)]">
            {previewError ? (
              <div className="px-3 py-3 text-[11px] text-danger">{previewError}</div>
            ) : (
              <pre className="max-h-[168px] overflow-auto px-3 py-2.5 font-mono text-[11px] leading-[1.55] text-tx2">
                {preview?.content
                  ? preview.content
                  : previewLoading
                    ? bilingual("正在生成脱敏预览…", "Generating masked preview…")
                    : bilingual("当前筛选范围暂无可导出记录", "No matching records to preview")}
              </pre>
            )}
          </div>
        </div>

        {/* Admin password confirmation when template uses secrets */}
        {usesSecrets && (
          <div className="flex flex-col gap-2 rounded-[9px] border border-amber/35 bg-amber/8 p-3">
            <div className="flex items-start gap-2 text-[11.5px] text-amber">
              <ShieldAlert size={15} strokeWidth={1.8} className="mt-0.5 shrink-0" />
              <div className="flex flex-col gap-0.5">
                <span className="font-semibold">
                  {bilingual(
                    "敏感凭据导出安全确认",
                    "Security Confirmation Required for Secret Export"
                  )}
                </span>
                <span className="text-[11px] text-tx2">
                  {requiresPasswordForSecrets
                    ? bilingual(
                        "导出明文密码、Token、API Key 或 2FA 密钥前，需重新输入管理员密码；导出行为将写入审计日志（绝不记录明文与密码），响应禁止缓存。",
                        "Re-enter the administrator password to export plaintext passwords, tokens, API keys, or 2FA secrets. This export is audit-logged without secret values and served with Cache-Control: no-store."
                      )
                    : bilingual(
                        "当前处于免密开发模式，导出仍将写入审计日志并禁用缓存；生产环境将强制要求管理员密码二次验证。",
                        "Auth is disabled in development mode; export is still audit-logged with no-store headers. Admin password verification is enforced in production."
                      )}
                </span>
              </div>
            </div>
            <div className="relative flex items-center gap-1.5">
              <Input
                type={showPassword ? "text" : "password"}
                autoComplete="current-password"
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  setExportError("");
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !exportBusy) {
                    void executeExport("download");
                  }
                }}
                placeholder={bilingual(
                  "请输入当前管理员密码以确认导出",
                  "Enter administrator password to confirm export"
                )}
                aria-label={bilingual("管理员密码确认", "Admin password confirmation")}
                className="pr-8"
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                aria-label={showPassword ? bilingual("隐藏密码", "Hide password") : bilingual("显示密码", "Show password")}
                className="absolute right-2 grid h-6 w-6 place-items-center rounded text-tx3 hover:text-tx"
              >
                {showPassword ? <EyeOff size={13} strokeWidth={1.7} /> : <Eye size={13} strokeWidth={1.7} />}
              </button>
            </div>
          </div>
        )}

        {exportError && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11.5px] text-danger">
            {exportError}
          </div>
        )}
      </div>
    </Dialog>
  );
}

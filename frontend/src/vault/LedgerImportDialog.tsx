import { useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, FileUp, Loader2, Upload, X } from "lucide-react";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { ApiError } from "@/lib/api";
import { toast } from "@/stores/toast";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Input, Pill, Segment, Select, Textarea } from "@/components/ui/primitives";
import {
  DEFAULT_IMPORT_TEMPLATES,
  previewLedgerImport,
  runLedgerImport,
  type LedgerImportConflictMode,
  type LedgerImportFormat,
  type LedgerImportPreviewResponse,
  type LedgerImportResponse,
} from "./assetLedgerApi";

export interface LedgerImportDialogProps {
  open: boolean;
  onClose: () => void;
  defaultSite?: string;
  onImported: () => void;
}

const CAP_LABELS: Record<string, () => string> = {
  password: () => bilingual("密码", "Password"),
  token: () => "Token",
  api_key: () => "API Key",
  totp: () => "TOTP",
};

export function LedgerImportDialog({
  open,
  onClose,
  defaultSite = "",
  onImported,
}: LedgerImportDialogProps) {
  useLocaleKey();

  const [content, setContent] = useState("");
  const [fileName, setFileName] = useState("");
  const [format, setFormat] = useState<LedgerImportFormat>("auto");
  const [template, setTemplate] = useState("{{email}}----{{password}}");
  const [site, setSite] = useState(defaultSite);
  const [status, setStatus] = useState<"active" | "review" | "expired">("active");
  const [onConflict, setOnConflict] = useState<LedgerImportConflictMode>("skip");

  const [preview, setPreview] = useState<LedgerImportPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState("");

  const [importing, setImporting] = useState(false);
  const [result, setResult] = useState<LedgerImportResponse | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const fileReadSeqRef = useRef(0);
  const previewAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!open) return;
    setSite((prev) => prev || defaultSite);
    setResult(null);
  }, [open, defaultSite]);

  useEffect(() => {
    if (!open) {
      previewAbortRef.current?.abort();
      return;
    }
    if (!content.trim()) {
      previewAbortRef.current?.abort();
      setPreview(null);
      setPreviewError("");
      setPreviewLoading(false);
      return;
    }

    const timer = window.setTimeout(() => {
      previewAbortRef.current?.abort();
      const controller = new AbortController();
      previewAbortRef.current = controller;
      setPreviewLoading(true);
      setPreviewError("");
      previewLedgerImport(
        {
          content,
          format,
          template: format === "template" ? template : "",
          default_site: site,
          default_status: status,
          on_conflict: onConflict,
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
          setPreview(null);
          setPreviewError(
            err instanceof ApiError
              ? err.detail
              : err instanceof Error
                ? err.message
                : bilingual("导入预检失败", "Import preview failed")
          );
        })
        .finally(() => {
          if (!controller.signal.aborted) setPreviewLoading(false);
        });
    }, 220);

    return () => {
      window.clearTimeout(timer);
    };
  }, [open, content, format, template, site, status, onConflict]);

  const handleFileChange = async (file: File | null | undefined) => {
    if (!file) return;
    const seq = ++fileReadSeqRef.current;
    try {
      const text = await file.text();
      if (seq !== fileReadSeqRef.current) return;
      setContent(text);
      setFileName(file.name);
      setResult(null);
    } catch {
      if (seq !== fileReadSeqRef.current) return;
      toast(bilingual("读取文件失败", "Failed to read file"), true);
    }
  };

  const clearContent = () => {
    fileReadSeqRef.current += 1;
    setContent("");
    setFileName("");
    setPreview(null);
    setPreviewError("");
    setResult(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const handleSubmit = async () => {
    if (!content.trim() || importing) return;
    setImporting(true);
    try {
      const res = await runLedgerImport({
        content,
        format,
        template: format === "template" ? template : "",
        default_site: site,
        default_status: status,
        on_conflict: onConflict,
      });
      setResult(res);
      onImported();
      if (res.failed_rows === 0) {
        toast(
          bilingual(
            `已导入 ${res.rows_imported} 个账号（新增 ${res.created_entries} / 更新 ${res.updated_entries} / 跳过 ${res.skipped_entries} 条凭据）`,
            `Imported ${res.rows_imported} account(s) (${res.created_entries} created, ${res.updated_entries} updated, ${res.skipped_entries} skipped)`
          )
        );
        clearContent();
        onClose();
      } else {
        toast(
          bilingual(
            `部分导入完成：成功 ${res.rows_imported} 行，异常 ${res.failed_rows} 行，请查看明细`,
            `Partial import: ${res.rows_imported} succeeded, ${res.failed_rows} failed`
          ),
          true
        );
      }
    } catch (err) {
      toast(
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : bilingual("批量导入失败", "Batch import failed"),
        true
      );
    } finally {
      setImporting(false);
    }
  };

  const canImport = Boolean(content.trim()) && !importing && !previewError && (preview ? preview.valid_rows > 0 : true);

  return (
    <Dialog
      open={open}
      onClose={() => !importing && onClose()}
      title={bilingual("一键导入账号资产", "One-Click Import Account Assets")}
      description={bilingual(
        "支持 TXT（---- / | / Tab 分隔）、自定义模板、CSV / TSV 与 JSON / JSONL；凭据将按类型加密写入保险库并自动关联台账。",
        "Supports TXT (---- / | / Tab), custom templates, CSV/TSV, and JSON/JSONL. Credentials are encrypted into the Vault and correlated automatically."
      )}
      width={720}
      footer={
        <>
          {content && (
            <Button size="sm" onClick={clearContent} disabled={importing}>
              <X size={12} />
              {bilingual("清空内容", "Clear")}
            </Button>
          )}
          <span className="flex-1" />
          <Button size="sm" onClick={onClose} disabled={importing}>
            {bilingual("关闭", "Close")}
          </Button>
          <Button size="sm" variant="primary" disabled={!canImport} onClick={() => void handleSubmit()}>
            {importing ? <Loader2 size={12} className="animate-spin" /> : <Upload size={12} />}
            {importing
              ? bilingual("正在导入…", "Importing…")
              : preview && preview.valid_rows > 0
                ? bilingual(`开始导入 (${preview.valid_rows} 条)`, `Import (${preview.valid_rows})`)
                : bilingual("开始导入", "Start Import")}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-3">
        {/* Format + default site + conflict controls */}
        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
          <label className="flex flex-col gap-1">
            <span className="text-[10.5px] font-medium text-tx2">
              {bilingual("默认站点（行内未含 site 时使用）", "Default Site (when omitted per row)")}
            </span>
            <Input
              value={site}
              onChange={(e) => setSite(e.target.value)}
              placeholder="github.com"
              className="font-mono text-[11.5px]"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[10.5px] font-medium text-tx2">
              {bilingual("默认状态", "Default Status")}
            </span>
            <Select
              size="sm"
              value={status}
              onChange={(v) => setStatus(v as "active" | "review" | "expired")}
              ariaLabel={bilingual("默认状态", "Default status")}
              options={[
                { value: "active", label: bilingual("有效 (active)", "Active") },
                { value: "review", label: bilingual("待复核 (review)", "Review") },
                { value: "expired", label: bilingual("已失效 (expired)", "Expired") },
              ]}
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-[10.5px] font-medium text-tx2">
              {bilingual("冲突策略", "On Conflict")}
            </span>
            <Select
              size="sm"
              value={onConflict}
              onChange={(v) => setOnConflict(v as LedgerImportConflictMode)}
              ariaLabel={bilingual("冲突策略", "Conflict strategy")}
              options={[
                { value: "skip", label: bilingual("跳过已有凭据", "Skip existing") },
                { value: "overwrite", label: bilingual("覆盖更新已有凭据", "Overwrite existing") },
              ]}
            />
          </label>
        </div>

        {/* Format mode selector + upload file button */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Segment<LedgerImportFormat>
            value={format}
            onChange={(v) => setFormat(v)}
            options={[
              { value: "auto", label: bilingual("自动识别", "Auto") },
              { value: "template", label: bilingual("自定义模板", "Template") },
              { value: "csv", label: "CSV / TSV" },
              { value: "jsonl", label: "JSON / JSONL" },
            ]}
          />
          <div className="flex items-center gap-2">
            {fileName && (
              <span className="max-w-[180px] truncate rounded border border-line bg-panel2 px-2 py-0.5 font-mono text-[10px] text-tx2">
                {fileName}
              </span>
            )}
            <input
              ref={fileInputRef}
              type="file"
              accept=".txt,.csv,.tsv,.json,.jsonl,text/plain,text/csv,application/json"
              className="hidden"
              onChange={(e) => void handleFileChange(e.target.files?.[0])}
            />
            <Button size="sm" onClick={() => fileInputRef.current?.click()}>
              <FileUp size={12} />
              {bilingual("选择文件导入", "Choose File")}
            </Button>
          </div>
        </div>

        {/* Template editor when in template mode */}
        {format === "template" && (
          <div className="flex flex-col gap-1.5 rounded-lg border border-line bg-panel2/50 p-2.5">
            <div className="flex flex-wrap items-center gap-1.5">
              {DEFAULT_IMPORT_TEMPLATES.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => setTemplate(preset.template)}
                  className={`rounded border px-2 py-0.5 text-[10px] transition-colors ${
                    template === preset.template
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-medium text-[var(--jh-brand)]"
                      : "border-line bg-panel text-tx2 hover:text-tx"
                  }`}
                >
                  {bilingual(preset.name, preset.name_en)}
                </button>
              ))}
            </div>
            <Input
              value={template}
              onChange={(e) => setTemplate(e.target.value)}
              placeholder="{{email}}----{{password}}----{{token}}----{{totp_secret}}"
              className="font-mono text-[11px]"
            />
          </div>
        )}

        {/* Paste area */}
        <Textarea
          rows={6}
          value={content}
          onChange={(e) => {
            setContent(e.target.value);
            if (!e.target.value) setFileName("");
          }}
          placeholder={bilingual(
            "粘贴账号清单（每行一条），或点击右上角「选择文件导入」：\nalice@example.com----MyPass123!----ghp_xxx----JBSWY3DPEHPK3PXP\ngithub.com----bob@example.com----BobPass456!\n也支持带表头的 CSV/TSV 或 JSON 数组 / JSONL。",
            "Paste account lines (one per row) or choose a file:\nalice@example.com----MyPass123!----ghp_xxx----JBSWY3DPEHPK3PXP\ngithub.com----bob@example.com----BobPass456!\nCSV/TSV with headers and JSON/JSONL are also supported."
          )}
          className="font-mono text-[11px]"
        />

        {/* Preview / validation status */}
        {previewLoading && (
          <div className="flex items-center gap-1.5 text-[11px] text-tx3">
            <Loader2 size={12} className="animate-spin" />
            <span>{bilingual("正在解析预检…", "Parsing & validating…")}</span>
          </div>
        )}

        {previewError && (
          <div className="flex items-center gap-1.5 rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            <AlertTriangle size={13} className="shrink-0" />
            <span>{previewError}</span>
          </div>
        )}

        {preview && !previewError && (
          <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/50 p-2.5">
            <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
              <Pill tone="accent">{preview.detected_format.toUpperCase()}</Pill>
              <Pill tone="ok">
                {bilingual(`有效 ${preview.valid_rows} 行`, `${preview.valid_rows} valid`)}
              </Pill>
              {preview.invalid_rows > 0 && (
                <Pill tone="err">
                  {bilingual(`异常 ${preview.invalid_rows} 行`, `${preview.invalid_rows} invalid`)}
                </Pill>
              )}
              <span className="ml-auto font-mono text-[10px] text-tx3">
                {bilingual(
                  `预计新增 ${preview.will_create_entries} · 更新 ${preview.will_update_entries} · 跳过 ${preview.will_skip_entries}`,
                  `+${preview.will_create_entries} new · ~${preview.will_update_entries} update · ${preview.will_skip_entries} skip`
                )}
              </span>
            </div>

            {preview.preview.length > 0 && (
              <div className="max-h-[160px] overflow-auto rounded border border-line bg-panel">
                <table className="w-full border-collapse text-left text-[10.5px]">
                  <thead>
                    <tr className="border-b border-line bg-panel2 text-[9.5px] text-tx3">
                      <th className="px-2 py-1">{bilingual("行", "#")}</th>
                      <th className="px-2 py-1">{bilingual("站点", "Site")}</th>
                      <th className="px-2 py-1">{bilingual("账号", "Account")}</th>
                      <th className="px-2 py-1">{bilingual("包含凭据（已脱敏）", "Credentials (masked)")}</th>
                      <th className="px-2 py-1">{bilingual("动作", "Action")}</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {preview.preview.slice(0, 8).map((row) => (
                      <tr key={`${row.line}-${row.site}-${row.account}`}>
                        <td className="px-2 py-1 font-mono text-tx3">{row.line}</td>
                        <td className="max-w-[120px] truncate px-2 py-1 font-mono text-tx">{row.site}</td>
                        <td className="max-w-[170px] truncate px-2 py-1 font-mono text-tx2">{row.account}</td>
                        <td className="px-2 py-1">
                          <div className="flex flex-wrap gap-1">
                            {row.capabilities.map((cap) => (
                              <span
                                key={cap}
                                className="rounded border border-line bg-panel2 px-1 py-px font-mono text-[9.5px] text-tx2"
                              >
                                {CAP_LABELS[cap] ? CAP_LABELS[cap]() : cap}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td className="px-2 py-1">
                          <Pill tone={row.action === "skip" ? "idle" : row.action === "update" ? "warn" : "ok"}>
                            {row.action}
                          </Pill>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {preview.errors.length > 0 && (
              <div className="max-h-[96px] overflow-auto rounded border border-danger/25 bg-danger/5 px-2.5 py-1.5 text-[10.5px] text-danger">
                {preview.errors.slice(0, 10).map((e, i) => (
                  <div key={`${e.line}-${i}`} className="font-mono">
                    {bilingual(`第 ${e.line} 行：${e.reason}`, `Line ${e.line}: ${e.reason}`)}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Partial import result report */}
        {result && (
          <div className="flex flex-col gap-1.5 rounded-lg border border-line bg-panel2/60 p-2.5 text-[11px]">
            <div className="flex items-center gap-1.5 font-medium text-tx">
              <CheckCircle2 size={13} className="text-teal" />
              <span>
                {bilingual(
                  `导入完成：成功 ${result.rows_imported} 行（新增 ${result.created_entries} / 更新 ${result.updated_entries} / 跳过 ${result.skipped_entries}），异常 ${result.failed_rows} 行`,
                  `Done: ${result.rows_imported} rows (${result.created_entries} new, ${result.updated_entries} updated, ${result.skipped_entries} skipped), ${result.failed_rows} failed`
                )}
              </span>
            </div>
            {result.errors.length > 0 && (
              <div className="max-h-[96px] overflow-auto font-mono text-[10px] text-danger">
                {result.errors.slice(0, 12).map((e, i) => (
                  <div key={`${e.line}-${i}`}>
                    {bilingual(`第 ${e.line} 行：${e.reason}`, `Line ${e.line}: ${e.reason}`)}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </Dialog>
  );
}

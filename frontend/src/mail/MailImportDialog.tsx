import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { useRef, useState } from "react";
import { FileUp, Upload, X } from "lucide-react";
import { Button, IconButton, Segment, Select, Textarea } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { fmtBytes } from "@/lib/format";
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
import { importAccounts, type ICloudMaster, type MailImportResponse } from "./mailApi";

export interface MailImportDialogProps {
  open: boolean;
  onClose: () => void;
  masters: ICloudMaster[];
  onImported: () => Promise<void> | void;
}

export function MailImportDialog({ open, onClose, masters, onImported }: MailImportDialogProps) {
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
    setImportDragOver(false);
    onClose();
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
        await onImported();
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
      onClose();
      resetImportFilesState({ forceClearText: true });
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("导入失败"), true);
    } finally {
      setImporting(false);
    }
  }

  return (
    <Dialog
      open={open}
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
  );
}

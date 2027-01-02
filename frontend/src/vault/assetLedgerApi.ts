import { api, get, post } from "@/lib/api";

export const MAX_LEDGER_TEMPLATE_LEN = 500;

export const NON_SECRET_EXPORT_FIELDS = [
  "site",
  "account",
  "email",
  "username",
  "status",
  "profile_name",
  "profile_id",
  "mail_kind",
  "tags",
  "notes",
  "run_id",
  "updated_at",
] as const;

export const SECRET_EXPORT_FIELDS = [
  "password",
  "token",
  "api_key",
  "secret",
  "totp_secret",
  "totp_code",
] as const;

export const ALLOWED_EXPORT_FIELDS = [
  ...NON_SECRET_EXPORT_FIELDS,
  ...SECRET_EXPORT_FIELDS,
] as const;

export type LedgerExportField = (typeof ALLOWED_EXPORT_FIELDS)[number];
export type LedgerExportFormat = "text" | "csv" | "jsonl";

export interface LedgerFieldSpec {
  field: string;
  label: string;
  label_en: string;
  secret: boolean;
}

export const DEFAULT_FIELD_SPECS: LedgerFieldSpec[] = [
  { field: "site", label: "站点", label_en: "Site", secret: false },
  { field: "account", label: "账号", label_en: "Account", secret: false },
  { field: "email", label: "邮箱", label_en: "Email", secret: false },
  { field: "username", label: "用户名", label_en: "Username", secret: false },
  { field: "status", label: "状态", label_en: "Status", secret: false },
  { field: "profile_name", label: "环境名称", label_en: "Profile Name", secret: false },
  { field: "profile_id", label: "环境 ID", label_en: "Profile ID", secret: false },
  { field: "mail_kind", label: "邮箱类型", label_en: "Mail Kind", secret: false },
  { field: "tags", label: "标签", label_en: "Tags", secret: false },
  { field: "notes", label: "备注", label_en: "Notes", secret: false },
  { field: "run_id", label: "来源任务", label_en: "Run ID", secret: false },
  { field: "updated_at", label: "更新时间", label_en: "Updated At", secret: false },
  { field: "password", label: "密码", label_en: "Password", secret: true },
  { field: "token", label: "令牌 Token", label_en: "Token", secret: true },
  { field: "api_key", label: "API Key", label_en: "API Key", secret: true },
  { field: "secret", label: "主密钥", label_en: "Primary Secret", secret: true },
  { field: "totp_secret", label: "2FA 种子", label_en: "TOTP Secret", secret: true },
  { field: "totp_code", label: "实时 2FA 码", label_en: "Live TOTP Code", secret: true },
];

export interface LedgerExportTemplatePreset {
  id: string;
  name: string;
  name_en: string;
  template: string;
  format: LedgerExportFormat;
  uses_secrets: boolean;
}

export const DEFAULT_EXPORT_TEMPLATES: LedgerExportTemplatePreset[] = [
  {
    id: "account_pass",
    name: "邮箱----密码",
    name_en: "Email----Password",
    template: "{{email}}----{{password}}",
    format: "text",
    uses_secrets: true,
  },
  {
    id: "full_4part",
    name: "四段式完整凭据",
    name_en: "4-Part Credentials",
    template: "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
    format: "text",
    uses_secrets: true,
  },
  {
    id: "site_cred",
    name: "站点制表符（含实时 2FA）",
    name_en: "Tab-Separated with Live TOTP",
    template: "{{site}}\t{{email}}\t{{password}}\t{{totp_code}}",
    format: "text",
    uses_secrets: true,
  },
  {
    id: "safe_inventory",
    name: "台账清单元数据（无敏感值）",
    name_en: "Non-Secret Inventory CSV",
    template: "{{site}},{{email}},{{status}},{{profile_name}},{{tags}}",
    format: "csv",
    uses_secrets: false,
  },
];

export interface LedgerSiteSummary {
  site: string;
  accounts_count: number;
  vault_count: number;
  mail_count: number;
  profile_count: number;
  latest_updated_at: number;
}

export interface LedgerMailInfo {
  email: string;
  kind: string;
  source: string;
  mail_status: string;
  label: string;
  tags: string[];
  usage_status: string;
  usage_purpose: string;
  registered_at: number | null;
}

export interface LedgerProfileInfo {
  id: string;
  name: string;
  site: string;
  proxy_region: string;
  locale: string;
  timezone: string;
  cookie_count: number;
  origin_count: number;
  updated_at: number;
}

export interface LedgerRunInfo {
  id: string;
  title: string;
  status: string;
}

export interface LedgerVaultEntrySummary {
  id: string;
  kind: string;
  label: string;
  status: string;
  has_secret: boolean;
  updated_at: number;
}

export interface LedgerAsset {
  asset_key: string;
  site: string;
  account: string;
  email: string;
  username: string;
  label: string;
  status: string;
  has_password: boolean;
  has_token: boolean;
  has_api_key: boolean;
  has_totp: boolean;
  has_bank_card: boolean;
  has_cookie?: boolean;
  has_profile: boolean;
  has_mail: boolean;
  totp_entry_id: string | null;
  vault_entry_ids: string[];
  vault_entries_summary?: LedgerVaultEntrySummary[];
  mail_info: LedgerMailInfo | null;
  profile_info: LedgerProfileInfo | null;
  profile_ids?: string[];
  run_id: string;
  run_title: string;
  run_info?: LedgerRunInfo | null;
  notes: string;
  tags: string[];
  updated_at: number;
}

export interface LedgerAssetsQuery {
  site?: string;
  status?: string;
  q?: string;
  has_profile?: boolean | null;
  has_totp?: boolean | null;
  limit?: number;
  offset?: number;
}

export interface LedgerAssetsResponse {
  assets: LedgerAsset[];
  total: number;
  templates: LedgerExportTemplatePreset[];
  allowed_fields: string[];
  secret_fields?: string[];
  field_specs?: LedgerFieldSpec[];
  requires_password_for_secrets?: boolean;
}

export interface LedgerExportPreviewRequest {
  asset_keys?: string[];
  site?: string;
  status?: string;
  q?: string;
  has_profile?: boolean | null;
  has_totp?: boolean | null;
  template: string;
  format?: LedgerExportFormat;
  include_header?: boolean;
}

export interface LedgerExportRequest extends LedgerExportPreviewRequest {
  password?: string;
}

export interface LedgerExportPreviewResponse {
  filename: string;
  media_type: string;
  format: LedgerExportFormat;
  fields: string[];
  uses_secrets: boolean;
  masked: boolean;
  count: number;
  total_matched: number;
  truncated: boolean;
  content: string;
}

export interface LedgerExportResponse {
  filename: string;
  media_type: string;
  content: string;
  count: number;
  total_matched?: number;
  truncated?: boolean;
  format?: LedgerExportFormat;
  fields?: string[];
  uses_secrets?: boolean;
}

export interface LiveTotpResponse {
  code: string;
  remaining_seconds: number;
  period: number;
  digits: number;
  algorithm?: string;
  expires_at?: number;
}

export interface TemplateValidationResult {
  valid: boolean;
  fields: string[];
  unknownFields: string[];
  error: string;
}

const SECRET_SET = new Set<string>(SECRET_EXPORT_FIELDS);

/**
 * Extract unique placeholder field names from a template in order of appearance.
 * Malformed or nested braces are ignored here; use `validateTemplateClient` for strict validation.
 */
export function extractTemplateFields(template: string): string[] {
  if (!template) return [];
  const fields: string[] = [];
  const seen = new Set<string>();
  const re = /\{\{\s*([a-zA-Z0-9_]+)\s*\}\}/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(template)) !== null) {
    const name = match[1];
    if (name && !seen.has(name)) {
      seen.add(name);
      fields.push(name);
    }
  }
  return fields;
}

/**
 * Mirror backend `validate_export_template` rules client-side for immediate UI feedback.
 */
export function validateTemplateClient(
  template: string,
  allowedFields: readonly string[] = ALLOWED_EXPORT_FIELDS
): TemplateValidationResult {
  if (typeof template !== "string" || !template.trim()) {
    return { valid: false, fields: [], unknownFields: [], error: "导出模板不能为空 / Export template cannot be empty" };
  }
  if (template.length > MAX_LEDGER_TEMPLATE_LEN) {
    return {
      valid: false,
      fields: [],
      unknownFields: [],
      error: `模板长度超出上限（最多 ${MAX_LEDGER_TEMPLATE_LEN} 字符）`,
    };
  }
  for (let i = 0; i < template.length; i += 1) {
    const ch = template[i];
    const code = ch.charCodeAt(0);
    if (ch === "\r" || ch === "\n") {
      return { valid: false, fields: [], unknownFields: [], error: "导出模板不能包含换行符" };
    }
    if ((code < 0x20 && ch !== "\t") || code === 0x7f) {
      return { valid: false, fields: [], unknownFields: [], error: "导出模板包含非法控制字符" };
    }
  }

  const allowedSet = new Set<string>(allowedFields);
  const fields: string[] = [];
  const seen = new Set<string>();
  const unknownFields: string[] = [];

  let i = 0;
  const n = template.length;
  while (i < n) {
    const ch = template[i];
    if (ch === "{") {
      if (i + 1 >= n || template[i + 1] !== "{") {
        return { valid: false, fields, unknownFields, error: "模板包含未配对的大括号 '{'" };
      }
      const start = i + 2;
      if (start < n && template[start] === "{") {
        return { valid: false, fields, unknownFields, error: "模板不支持嵌套大括号" };
      }
      const end = template.indexOf("}}", start);
      if (end < 0) {
        return { valid: false, fields, unknownFields, error: "模板占位符未闭合（缺少 '}}'）" };
      }
      const inner = template.slice(start, end);
      if (inner.includes("{") || inner.includes("}")) {
        return { valid: false, fields, unknownFields, error: "模板不支持嵌套或畸形大括号" };
      }
      const afterClose = end + 2;
      if (afterClose < n && template[afterClose] === "}") {
        return { valid: false, fields, unknownFields, error: "模板包含多余的闭合大括号 '}'" };
      }
      const fieldName = inner.trim();
      if (!fieldName) {
        return { valid: false, fields, unknownFields, error: "模板包含空的占位符 '{{}}'" };
      }
      if (!/^[a-zA-Z0-9_]+$/.test(fieldName)) {
        return { valid: false, fields, unknownFields, error: `模板占位符格式非法: ${fieldName}` };
      }
      if (!allowedSet.has(fieldName)) {
        if (!unknownFields.includes(fieldName)) unknownFields.push(fieldName);
      } else if (!seen.has(fieldName)) {
        seen.add(fieldName);
        fields.push(fieldName);
      }
      i = afterClose;
      continue;
    }
    if (ch === "}") {
      return { valid: false, fields, unknownFields, error: "模板包含未配对的大括号 '}'" };
    }
    i += 1;
  }

  if (unknownFields.length > 0) {
    return {
      valid: false,
      fields,
      unknownFields,
      error: `不支持的导出字段: ${unknownFields.join(", ")}`,
    };
  }
  if (fields.length === 0) {
    return {
      valid: false,
      fields: [],
      unknownFields: [],
      error: "模板至少需要包含一个有效字段占位符（例如 {{email}}）",
    };
  }
  return { valid: true, fields, unknownFields: [], error: "" };
}

/**
 * Determine whether a template string or extracted field list requires secret decryption.
 */
export function templateUsesSecrets(
  templateOrFields: string | readonly string[],
  secretFields?: readonly string[]
): boolean {
  const fields =
    typeof templateOrFields === "string"
      ? extractTemplateFields(templateOrFields)
      : templateOrFields;
  const secrets = secretFields ? new Set<string>(secretFields) : SECRET_SET;
  return fields.some((field) => secrets.has(field.trim()));
}

/**
 * Serialize query params for `GET /api/ledger/assets`, omitting empty/null/undefined entries.
 */
export function buildLedgerAssetsQueryString(params: LedgerAssetsQuery = {}): string {
  const sp = new URLSearchParams();
  const site = (params.site ?? "").trim();
  const status = (params.status ?? "").trim();
  const q = (params.q ?? "").trim();
  if (site) sp.set("site", site);
  if (status) sp.set("status", status);
  if (q) sp.set("q", q);
  if (typeof params.has_profile === "boolean") {
    sp.set("has_profile", params.has_profile ? "true" : "false");
  }
  if (typeof params.has_totp === "boolean") {
    sp.set("has_totp", params.has_totp ? "true" : "false");
  }
  if (typeof params.limit === "number" && Number.isFinite(params.limit) && params.limit > 0) {
    sp.set("limit", String(Math.floor(params.limit)));
  }
  if (typeof params.offset === "number" && Number.isFinite(params.offset) && params.offset > 0) {
    sp.set("offset", String(Math.floor(params.offset)));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

/**
 * Serialize request payload for `/api/ledger/export/preview` and `/api/ledger/export`.
 */
export function buildLedgerExportBody(req: LedgerExportRequest): Record<string, unknown> {
  const body: Record<string, unknown> = {
    template: req.template,
    format: req.format ?? "text",
    include_header: Boolean(req.include_header),
  };
  if (Array.isArray(req.asset_keys) && req.asset_keys.length > 0) {
    body.asset_keys = Array.from(new Set(req.asset_keys.map((k) => k.trim()).filter(Boolean)));
  }
  const site = (req.site ?? "").trim();
  if (site) body.site = site;
  const status = (req.status ?? "").trim();
  if (status) body.status = status;
  const q = (req.q ?? "").trim();
  if (q) body.q = q;
  if (typeof req.has_profile === "boolean") body.has_profile = req.has_profile;
  if (typeof req.has_totp === "boolean") body.has_totp = req.has_totp;
  if (typeof req.password === "string" && req.password.length > 0) {
    body.password = req.password;
  }
  return body;
}

export async function fetchLedgerSites(signal?: AbortSignal): Promise<LedgerSiteSummary[]> {
  const data = await get<{ sites?: LedgerSiteSummary[] }>("/api/ledger/sites", signal);
  return Array.isArray(data?.sites) ? data.sites : [];
}

export async function fetchLedgerAssets(
  params: LedgerAssetsQuery = {},
  signal?: AbortSignal
): Promise<LedgerAssetsResponse> {
  const qs = buildLedgerAssetsQueryString(params);
  const data = await get<LedgerAssetsResponse>(`/api/ledger/assets${qs}`, signal);
  return {
    assets: Array.isArray(data?.assets) ? data.assets : [],
    total: Number(data?.total ?? 0),
    templates: Array.isArray(data?.templates) && data.templates.length > 0 ? data.templates : DEFAULT_EXPORT_TEMPLATES,
    allowed_fields:
      Array.isArray(data?.allowed_fields) && data.allowed_fields.length > 0
        ? data.allowed_fields
        : [...ALLOWED_EXPORT_FIELDS],
    secret_fields:
      Array.isArray(data?.secret_fields) && data.secret_fields.length > 0
        ? data.secret_fields
        : [...SECRET_EXPORT_FIELDS],
    field_specs:
      Array.isArray(data?.field_specs) && data.field_specs.length > 0
        ? data.field_specs
        : DEFAULT_FIELD_SPECS,
    requires_password_for_secrets: data?.requires_password_for_secrets,
  };
}

export async function previewLedgerExport(
  req: LedgerExportPreviewRequest,
  signal?: AbortSignal
): Promise<LedgerExportPreviewResponse> {
  const body = buildLedgerExportBody(req);
  return api<LedgerExportPreviewResponse>("/api/ledger/export/preview", {
    method: "POST",
    body,
    signal,
  });
}

export async function runLedgerExport(req: LedgerExportRequest): Promise<LedgerExportResponse> {
  const body = buildLedgerExportBody(req);
  return post<LedgerExportResponse>("/api/ledger/export", body);
}

export async function fetchLiveTotpCode(
  entryId: string,
  purpose: "view" | "copy" = "copy"
): Promise<LiveTotpResponse> {
  return post<LiveTotpResponse>(`/api/vault/entries/${encodeURIComponent(entryId)}/totp`, {
    confirm: true,
    purpose,
  });
}

export function triggerTextFileDownload(
  filename: string,
  content: string,
  mediaType = "text/plain; charset=utf-8"
): void {
  const blob = new Blob([content], { type: mediaType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename || "jinghong-ledger-export.txt";
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------------------------------------------------------------------------
// One-Click Batch Import Types & Helpers
// ---------------------------------------------------------------------------

export type LedgerImportFormat = "auto" | "template" | "csv" | "jsonl";
export type LedgerImportConflictMode = "skip" | "overwrite";

export interface LedgerImportTemplatePreset {
  id: string;
  name: string;
  name_en: string;
  template: string;
}

export const DEFAULT_IMPORT_TEMPLATES: LedgerImportTemplatePreset[] = [
  {
    id: "email_pass",
    name: "邮箱----密码",
    name_en: "Email ---- Password",
    template: "{{email}}----{{password}}",
  },
  {
    id: "full_4part",
    name: "邮箱----密码----Token----TOTP",
    name_en: "Email ---- Password ---- Token ---- TOTP",
    template: "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
  },
  {
    id: "site_email_pass",
    name: "站点----邮箱----密码",
    name_en: "Site ---- Email ---- Password",
    template: "{{site}}----{{email}}----{{password}}",
  },
  {
    id: "account_pass_totp",
    name: "账号----密码----TOTP",
    name_en: "Account ---- Password ---- TOTP",
    template: "{{account}}----{{password}}----{{totp_secret}}",
  },
];

export interface LedgerImportRequest {
  content: string;
  format?: LedgerImportFormat;
  template?: string;
  default_site?: string;
  default_status?: "active" | "review" | "expired";
  on_conflict?: LedgerImportConflictMode;
}

export interface LedgerImportPreviewRow {
  line: number;
  site: string;
  account: string;
  email: string;
  capabilities: string[];
  status: string;
  notes: string;
  action: "create" | "update" | "skip" | "merge";
}

export interface LedgerImportErrorRow {
  line: number;
  reason: string;
}

export interface LedgerImportPreviewResponse {
  detected_format: string;
  total_rows: number;
  valid_rows: number;
  invalid_rows: number;
  will_create_entries: number;
  will_update_entries: number;
  will_skip_entries: number;
  preview: LedgerImportPreviewRow[];
  errors: LedgerImportErrorRow[];
}

export interface LedgerImportResponse {
  ok: boolean;
  detected_format: string;
  total_rows: number;
  valid_rows: number;
  rows_imported: number;
  created_entries: number;
  updated_entries: number;
  skipped_entries: number;
  failed_rows: number;
  errors: LedgerImportErrorRow[];
}

export async function previewLedgerImport(
  req: LedgerImportRequest,
  signal?: AbortSignal
): Promise<LedgerImportPreviewResponse> {
  return api<LedgerImportPreviewResponse>("/api/ledger/import/preview", {
    method: "POST",
    body: {
      content: req.content,
      format: req.format ?? "auto",
      template: req.template ?? "",
      default_site: (req.default_site ?? "").trim(),
      default_status: req.default_status ?? "active",
      on_conflict: req.on_conflict ?? "skip",
    },
    signal,
  });
}

export async function runLedgerImport(req: LedgerImportRequest): Promise<LedgerImportResponse> {
  return post<LedgerImportResponse>("/api/ledger/import", {
    content: req.content,
    format: req.format ?? "auto",
    template: req.template ?? "",
    default_site: (req.default_site ?? "").trim(),
    default_status: req.default_status ?? "active",
    on_conflict: req.on_conflict ?? "skip",
  });
}

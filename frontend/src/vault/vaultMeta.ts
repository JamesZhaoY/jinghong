import { tr } from "@/i18n";
export const VAULT_KINDS = ["account", "api_key", "token", "cookie", "totp", "bank_card"] as const;
export type VaultKind = (typeof VAULT_KINDS)[number];

export const VAULT_STATUSES = ["active", "review", "expired"] as const;
export type VaultStatus = (typeof VAULT_STATUSES)[number];

export const KIND_LABEL: Record<string, string> = {
  get account() { return tr("账号"); },
  get api_key() { return tr("密钥"); },
  get token() { return tr("令牌"); },
  cookie: "Cookie",
  get totp() { return tr("2FA 令牌"); },
  get bank_card() { return tr("银行卡"); },
};

export const STATUS_LABEL: Record<string, string> = {
  get active() { return tr("有效"); },
  get review() { return tr("待复核"); },
  get expired() { return tr("已失效"); },
};

export const STATUS_TONE: Record<string, "ok" | "warn" | "err"> = {
  active: "ok",
  review: "warn",
  expired: "err",
};

export function siteInitial(site: string) {
  const s = String(site || "").trim();
  if (!s) return "?";
  const stripped = s.replace(/^https?:\/\//, "");
  return stripped.slice(0, 2).toLowerCase();
}

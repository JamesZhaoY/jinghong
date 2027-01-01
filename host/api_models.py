"""Pydantic request payload models for the Host API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from .task_policy import TaskOptions


class ProviderPayload(BaseModel):
    id: str = ""
    name: str
    protocol: str  # openai_chat | openai_responses | anthropic_messages | gemini_native | typesafe_systemone
    base_url: str
    model: str
    models: list[str] | None = None
    model_configs: dict[str, dict[str, Any]] | None = None
    api_key: str = ""
    api_keys: list[str] = Field(default_factory=list)
    key_meta: dict[str, dict[str, Any]] | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""
    # 0 = 未指定：编辑同一模型时保留原配置，否则使用默认值。
    max_tokens: int = 0
    context_window: int = Field(default=0, ge=0)
    input_price_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    output_price_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    is_default: bool = False
    is_vision: bool = False
    vision_model: str | None = None
    is_utility: bool | None = None
    utility_model: str | None = None
    is_judge: bool | None = None
    judge_model: str | None = None
    reasoning_effort: str = ""
    reasoning_efforts: list[str] = Field(default_factory=list)


class ProviderDefaultPayload(BaseModel):
    model: str = ""


class ProviderTestPayload(BaseModel):
    model: str = ""


class ProviderKeyEntryInput(BaseModel):
    api_key: str
    note: str = ""
    enabled: bool = True
    is_primary: bool = False
    allowed_models: list[str] = Field(default_factory=list)
    max_concurrency: int = Field(default=0, ge=0, le=1000)
    balance_note: str = ""
    spend_limit: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class ProviderKeysAddPayload(BaseModel):
    raw_keys: str = ""
    keys: list[ProviderKeyEntryInput] = Field(default_factory=list)


class ProviderKeyPatchPayload(BaseModel):
    api_key: str | None = None
    note: str | None = None
    enabled: bool | None = None
    is_primary: bool | None = None
    allowed_models: list[str] | None = None
    max_concurrency: int | None = Field(default=None, ge=0, le=1000)
    balance_note: str | None = None
    spend_limit: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)

class ProviderFetchModelsPayload(BaseModel):
    id: str = ""
    protocol: str = "openai_chat"
    base_url: str
    api_key: str = ""
    api_keys: list[str] = Field(default_factory=list)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""

class ProxyImportPayload(BaseModel):
    raw_text: str
    region_default: str = "any"
    default_protocol: str = "socks5h"

class ProxyClearPayload(BaseModel):
    only_failed: bool = True

class ProxyAllocatePayload(BaseModel):
    slot_id: int = 1
    proxy_id: str = ""
    region: str = "any"
    sticky_session: str = ""
    allow_direct_fallback: bool | None = None

class MailImportFileItem(BaseModel):
    filename: str = ""
    content: str = ""


class MailImportPayload(BaseModel):
    raw_text: str = ""
    files: list[MailImportFileItem] | None = None
    default_kind: str = "auto"
    icloud_master_email: str = ""
    allow_kind_overwrite: bool = False

class ICloudMasterPayload(BaseModel):
    email: str
    app_password: str = ""
    imap_host: str = "imap.mail.me.com"
    imap_port: int = 993

class MailLeasePayload(BaseModel):
    target_scope: str = "manual"
    strategy: str = "cursor"
    specific_email: str = ""
    provider: str = "any"
    domain: str = ""
    site_key: str = ""
    purpose: str = "register"
    include_tag_ids: list[str] = Field(default_factory=list)
    exclude_tag_ids: list[str] = Field(default_factory=list)
    run_id: str = ""
    browser_id: str = ""

class MailTagCreatePayload(BaseModel):
    name: str
    color: str = "slate"
    sort_order: int = 0

class MailTagUpdatePayload(BaseModel):
    name: str | None = None
    color: str | None = None
    sort_order: int | None = None

class MailAccountTagsSetPayload(BaseModel):
    tag_ids: list[str] = Field(default_factory=list)

class MailAccountTagsBatchPayload(BaseModel):
    emails: list[str] = Field(default_factory=list)
    add_tag_ids: list[str] = Field(default_factory=list)
    remove_tag_ids: list[str] = Field(default_factory=list)

class MailSiteUsageReportPayload(BaseModel):
    status: str
    run_id: str = ""
    evidence: str = ""
    note: str = ""

class MailQueryPayload(BaseModel):
    email: str
    top: int = 10
    subject_keyword: str = ""
    sender_keyword: str = ""
    include_sanitized_body: bool = True

class ICloudAliasPayload(BaseModel):
    account_id: str
    label: str = "jinghong"

class DomainMailProviderPayload(BaseModel):
    id: str = ""
    name: str = ""
    base_url: str
    admin_password: str = ""
    clear_admin_password: bool = False
    site_password: str = ""
    clear_site_password: bool = False
    default_domain: str = ""
    domains: list[str] | None = None
    random_subdomain_domains: list[str] | None = None
    enable_prefix: bool = True
    enable_random_subdomain: bool = False
    name_prefix: str = ""
    name_length: int = 10
    auto_create_on_lease: bool = True
    enabled: bool = True
    disable_admin_password_check: bool | None = None
    server_version: str | None = None

class DomainMailProviderTestPayload(BaseModel):
    provider_id: str = ""
    base_url: str
    admin_password: str = ""
    clear_admin_password: bool = False
    site_password: str = ""
    clear_site_password: bool = False

class DomainMailCreatePayload(BaseModel):
    provider_id: str
    name: str = ""
    domain: str = ""
    label: str = ""
    enable_prefix: bool | None = None
    enable_random_subdomain: bool | None = None

class DomainMailSyncPayload(BaseModel):
    provider_id: str
    max_count: int = 200

class WorkspaceCleanupPayload(BaseModel):
    scope: Literal["tmp", "artifacts", "workspace", "both", "all"]
    confirm: Literal[True]

class VaultEntryPayload(BaseModel):
    site: str
    kind: Literal["account", "api_key", "token", "cookie", "totp", "bank_card"] = "account"
    label: str
    account: str = ""
    secret: str = ""
    card_number: str = ""
    card_expiry: str = ""
    card_cvv: str = ""
    note: str = ""
    status: Literal["active", "review", "expired"] = "active"

class VaultEntryPatchPayload(BaseModel):
    site: str | None = None
    kind: Literal["account", "api_key", "token", "cookie", "totp", "bank_card"] | None = None
    label: str | None = None
    account: str | None = None
    secret: str | None = None
    card_number: str | None = None
    card_expiry: str | None = None
    card_cvv: str | None = None
    note: str | None = None
    status: Literal["active", "review", "expired"] | None = None

class VaultRevealPayload(BaseModel):
    confirm: bool = False
    purpose: Literal["reveal", "copy"] = "reveal"
    field: Literal["all", "card_number", "cvv"] = "all"

class VaultTotpPayload(BaseModel):
    confirm: bool = False
    purpose: Literal["view", "copy"] = "view"

class DocumentPayload(BaseModel):
    site: str = ""
    title: str
    summary: str = ""
    body_md: str = ""
    tags: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"
    source_run_id: str = ""
    evidence: list[Any] = Field(default_factory=list)

class DocumentPatchPayload(BaseModel):
    site: str | None = None
    title: str | None = None
    summary: str | None = None
    body_md: str | None = None
    tags: list[str] | None = None
    confidence: Literal["low", "medium", "high"] | None = None
    source_run_id: str | None = None
    evidence: list[Any] | None = None

class DocumentUploadPayload(BaseModel):
    filename: str = ""
    content: str = ""

class ProposalPatchPayload(BaseModel):
    payload: dict[str, Any]
    summary: str | None = None
    expected_hash: str | None = None

class ProposalApprovePayload(BaseModel):
    expected_hash: str
    note: str = ""

class ProposalRejectPayload(BaseModel):
    note: str = ""
    expected_hash: str | None = None

class AgentStartPayload(BaseModel):
    task_options: TaskOptions | None = None
    prompt: str = ""
    provider_id: str = ""
    reasoning_effort: str | None = None
    run_id: str = ""
    folder_id: str = ""
    max_steps: int = Field(default=0, ge=0)
    max_tokens: int = Field(default=0, ge=0)
    max_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    # Targets the operator picked by hand before sending (document/vault ids).
    # A hand-picked target is pre-authorized; autonomous calls still pause for approval.
    reference_targets: list[dict[str, str]] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)

class AgentSteerPayload(BaseModel):
    content: str = ""
    reference_targets: list[dict[str, str]] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)

class AgentResumePayload(BaseModel):
    note: str = ""
    action: Literal["submit", "confirm", "cancel", "skip"] = "submit"
    selected: list[str] = Field(default_factory=list)
    custom_text: str = ""

class AgentReferenceApprovalPayload(BaseModel):
    decision: str = "approve"
    scope: str = "once"
    request_id: str = ""

class AgentRunPatchPayload(BaseModel):
    title: str | None = None
    is_pinned: bool | None = None
    is_archived: bool | None = None
    folder_id: str | None = None

class AgentPlanActionPayload(BaseModel):
    step_id: str
    action: str  # focus | skip | retry
    note: str = ""
    continue_run: bool = False
    provider_id: str = ""

class AgentAutoTitlePayload(BaseModel):
    provider_id: str = ""

class AgentRunBudgetPayload(BaseModel):
    max_steps: int = Field(default=0, ge=0)
    max_tokens: int = Field(default=0, ge=0)
    max_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class AgentRunForkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    round_index: int = Field(..., ge=1)
    title: str = Field(default="", max_length=160)

class AgentFolderPayload(BaseModel):
    name: str

class RuntimeInstallPayload(BaseModel):
    version: str = ""
    mode: str = "install"

class AppUpdatePayload(BaseModel):
    tag: str = ""
    force: bool = False

class AppRollbackPayload(BaseModel):
    force: bool = False

class YesCaptchaTestPayload(BaseModel):
    api_base: str | None = None
    client_key: str | None = None

class BrowserStartPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    browser_engine: str = ""
    use_slot_id: int = 0
    use_proxy: bool = True
    capture_id: str = ""
    block_heavy_media: bool | None = None
    block_trackers: bool | None = None
    reset: bool = False
    profile_id: str = ""
    firefox_user_prefs: dict[str, Any] = Field(default_factory=dict)
    camou_config: dict[str, Any] = Field(default_factory=dict)
    fingerprint: dict[str, Any] = Field(default_factory=dict)
    humanize: Literal["off", "balanced", "strict"] | None = None

class BrowserProfileUpsertPayload(BaseModel):
    id: str = ""
    name: str
    site: str = ""
    proxy_region: str = "any"
    locale: str = "en-US"
    timezone: str = "UTC"
    notes: str = ""
    fingerprint: dict[str, Any] | None = None
    capture_from_session: bool = False
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""

class BackupExportPayload(BaseModel):
    password: str

class BackupImportPayload(BaseModel):
    bundle: str
    password: str
    mode: Literal["merge", "replace"] = "merge"

class BrowserSessionPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    include_children: bool = False

class LoginPayload(BaseModel):
    username: str = ""
    password: str = ""
    remember: bool = False

class SetupPayload(BaseModel):
    username: str = "admin"
    password: str = ""
    setup_token: str = ""

class PasswordChangePayload(BaseModel):
    old_password: str = ""
    new_password: str = ""

class SessionRevokePayload(BaseModel):
    session_id: str = ""

class SourceScriptPayload(BaseModel):
    site: str = ""
    title: str
    filename: str = ""
    language: str = "python"
    description: str = ""
    code: str
    tags: list[str] = Field(default_factory=list)
    default_use_proxy: bool = True
    default_proxy_region: str = "any"
    default_use_mail: bool = True
    default_mail_provider: str = "any"
    default_mail_domain: str = ""
    source_run_id: str = ""


class SourceImportItemPayload(BaseModel):
    site: str = ""
    title: str = ""
    filename: str = ""
    language: str = ""
    description: str = ""
    code: str = ""
    tags: list[str] = Field(default_factory=list)
    default_use_proxy: bool | None = None
    default_proxy_region: str = ""
    default_use_mail: bool | None = None
    default_mail_provider: str = ""
    default_mail_domain: str = ""


class SourceImportPayload(BaseModel):
    items: list[SourceImportItemPayload] = Field(default_factory=list)
    zip_b64: str = ""
    default_site: str = ""
    default_tags: list[str] = Field(default_factory=list)
    default_use_proxy: bool = True
    default_use_mail: bool = True
    conflict_mode: Literal["rename", "overwrite", "skip"] = "rename"
    dry_run: bool = False

class SourceScriptPatchPayload(BaseModel):
    site: str | None = None
    title: str | None = None
    filename: str | None = None
    language: str | None = None
    description: str | None = None
    code: str | None = None
    tags: list[str] | None = None
    default_use_proxy: bool | None = None
    default_proxy_region: str | None = None
    default_use_mail: bool | None = None
    default_mail_provider: str | None = None
    default_mail_domain: str | None = None
    schedule_enabled: bool | None = None
    schedule_interval_min: int | None = None
    schedule_params: dict[str, Any] | None = None

class SourceInspectPayload(BaseModel):
    code: str = ""
    language: str = "python"

class SourceRunPayload(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)
    extra_args: list[str] | str = Field(default_factory=list)
    extra_env: dict[str, str] = Field(default_factory=dict)
    use_proxy: bool | None = None
    proxy_region: str | None = None
    use_mail: bool | None = None
    mail_provider: str | None = None
    mail_domain: str | None = None
    timeout_sec: float = 300.0
    vault_ids: list[str] = Field(default_factory=list)
    auto_save_vault: bool = False


class VaultBatchIdsPayload(BaseModel):
    ids: list[str] = Field(default_factory=list)


class VaultBatchStatusPayload(BaseModel):
    ids: list[str] = Field(default_factory=list)
    status: Literal["active", "review", "expired"]


class MailAccountsBatchDeletePayload(BaseModel):
    emails: list[str] = Field(default_factory=list)


class ResourceReclaimPayload(BaseModel):
    targets: list[str] = Field(default_factory=lambda: ["all"])
    dry_run: bool = False
    preview_id: str = ""

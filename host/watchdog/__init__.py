"""Host-side System Watchdog security policy layer for jinghong.

Pure Python 3.12 stdlib implementation providing defense-in-depth for:
1. Model outbound secret/PII detection and isolated placeholder substitution.
2. Untrusted inbound content normalization, hidden-content stripping, and injection flagging.
3. Pre-execution tool action gating (risk notice, scoped human confirmation, fail-closed block).
4. Redacted SQLite event ledger (never persists plaintext secrets or placeholder mappings).

Note: Prompt instructions are never treated as a security boundary, and this policy
layer cannot be disabled or downgraded by model tool calls. It reduces exposure risk
but does not claim "zero leak" guarantees.
"""

from .detectors import (
    Finding,
    InboundFinding,
    detect_hidden_and_injections,
    detect_secrets,
    is_placeholder_token,
    luhn_check,
    normalize_hidden_content,
    secret_digest,
)
from .inbound import (
    TOOL_INBOUND_POLICY,
    TrustLevel,
    isolate_uploaded_attachment_text,
    normalize_and_isolate_external_content,
)
from .ledger import WatchdogLedger
from .outbound import (
    WatchdogScope,
    WatchdogThinkingIntegrityError,
    current_watchdog_scope,
    sanitize_for_outbound,
    watchdog_scope,
)
from .policy import (
    RESTORATION_ALLOWED_ACTIONS,
    TOOL_RISK_CLASS,
    VALID_MODES,
    GateDecision,
    WatchdogBlockedError,
    WatchdogConfig,
    WatchdogMode,
    evaluate_action_gate,
    normalize_mode,
    validate_config_patch,
)
from .service import SystemWatchdog

__all__ = [
    "Finding",
    "GateDecision",
    "InboundFinding",
    "RESTORATION_ALLOWED_ACTIONS",
    "SystemWatchdog",
    "TOOL_INBOUND_POLICY",
    "TOOL_RISK_CLASS",
    "TrustLevel",
    "VALID_MODES",
    "WatchdogThinkingIntegrityError",
    "WatchdogBlockedError",
    "WatchdogConfig",
    "WatchdogLedger",
    "WatchdogMode",
    "WatchdogScope",
    "current_watchdog_scope",
    "detect_hidden_and_injections",
    "detect_secrets",
    "evaluate_action_gate",
    "is_placeholder_token",
    "isolate_uploaded_attachment_text",
    "luhn_check",
    "normalize_and_isolate_external_content",
    "normalize_hidden_content",
    "normalize_mode",
    "sanitize_for_outbound",
    "secret_digest",
    "validate_config_patch",
    "watchdog_scope",
]

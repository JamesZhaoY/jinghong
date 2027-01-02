"""Domain APIRouter modules for the jinghong Host Web Console."""

from ._ctx import AppContext
from .agent_sandbox import build_agent_sandbox_router
from .asset_ledger import build_asset_ledger_router
from .assets import build_assets_router
from .auth_system import build_auth_system_router
from .llm_analytics import build_llm_analytics_router
from .mail import build_mail_router
from .network_inspector import build_network_inspector_router
from .profiles import build_profiles_router
from .providers_proxies import build_providers_proxies_router
from .realtime import build_realtime_router
from .source_jobs import build_source_jobs_router

__all__ = [
    "AppContext",
    "build_agent_sandbox_router",
    "build_asset_ledger_router",
    "build_assets_router",
    "build_auth_system_router",
    "build_llm_analytics_router",
    "build_mail_router",
    "build_network_inspector_router",
    "build_profiles_router",
    "build_providers_proxies_router",
    "build_realtime_router",
    "build_source_jobs_router",
]

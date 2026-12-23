"""Domain APIRouter modules for the jinghong Host Web Console."""

from ._ctx import AppContext
from .agent_sandbox import build_agent_sandbox_router
from .assets import build_assets_router
from .auth_system import build_auth_system_router
from .mail import build_mail_router
from .providers_proxies import build_providers_proxies_router
from .realtime import build_realtime_router

__all__ = [
    "AppContext",
    "build_agent_sandbox_router",
    "build_assets_router",
    "build_auth_system_router",
    "build_mail_router",
    "build_providers_proxies_router",
    "build_realtime_router",
]

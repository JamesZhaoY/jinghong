"""Which hostnames Caddy may request an on-demand certificate for.

Caddy calls `ask <url>` before issuing. Returning 2xx approves, 4xx rejects. Without
this guard, on-demand issuance would let anyone who can reach :443 burn through
certificates for arbitrary names.

Policy: only private/LAN addresses and single-label `.local` hostnames. Public names
must go through the explicit-domain path (set JINGHONG_HTTPS_HOST), where Caddy obtains
a real certificate instead of minting one with our local CA.
"""

from __future__ import annotations

import ipaddress
import re

_ALLOWED_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.local$")


def _is_private_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # Loopback is how the host itself reaches the stack; link-local covers the
    # 169.254.x.x fallbacks some routers hand out.
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _is_local_name(host: str) -> bool:
    return bool(_ALLOWED_HOST_RE.match(host))


def allow_domain(raw: str) -> tuple[bool, str]:
    """Return (allowed, normalized_host)."""
    host = (raw or "").strip().lower()
    # Caddy passes the identifier verbatim; strip a port and any trailing dot that
    # clients sometimes append.
    if host.startswith("["):  # [::1]:443 style
        host = host.split("]", 1)[0].lstrip("[")
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    host = host.rstrip(".")

    if not host:
        return False, ""
    if _is_private_ip(host):
        return True, host
    if _is_local_name(host):
        return True, host
    return False, host

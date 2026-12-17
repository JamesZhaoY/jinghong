"""Pure-stdlib peer IP verification helpers for the air-gapped Sandbox RPC server."""

from __future__ import annotations

import ipaddress


def normalize_peer_ip(raw: str) -> str:
    """Parse an IPv4/IPv6 address and unwrap IPv4-mapped IPv6 (`::ffff:x.x.x.x`)."""
    try:
        addr = ipaddress.ip_address((raw or "").strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return (raw or "").strip()


def check_sandbox_rpc_peer(
    raw_peer: str,
    *,
    in_docker: bool,
    self_ips: frozenset[str],
    allowed_gateway_ips: frozenset[str],
) -> tuple[bool, str]:
    """Verify whether `raw_peer` is permitted to invoke Sandbox RPC endpoints.

    In Docker (`in_docker=True`), rejects any invalid, loopback (`127.0.0.0/8`, `::1`,
    `::ffff:127.*`), unspecified (`0.0.0.0`, `::`), or container-local IP, and requires
    a positive match against `allowed_gateway_ips` (the resolved `proxy-gateway` peer).
    """
    if not in_docker:
        return True, ""
    try:
        addr = ipaddress.ip_address((raw_peer or "").strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
    except ValueError:
        return False, "Local sandbox RPC access denied"
    norm_peer = str(addr)
    if addr.is_loopback or addr.is_unspecified or norm_peer in self_ips:
        return False, "Local sandbox RPC access denied"
    if not allowed_gateway_ips or norm_peer not in allowed_gateway_ips:
        return False, "Sandbox RPC restricted to proxy-gateway"
    return True, ""

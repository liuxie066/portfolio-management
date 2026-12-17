"""Bind-host, CIDR, and client-address safety checks for the HTTP service."""
from __future__ import annotations

import ipaddress
import os
from typing import Any, Iterable, Optional, Union


ALLOW_REMOTE_ENV = "PORTFOLIO_SERVICE_ALLOW_REMOTE"
LOOPBACK_NAMES = {"localhost"}
_TRUE_VALUES = {"1", "true", "yes", "on"}

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

DEFAULT_LYNX_ALLOWED_CIDRS: tuple[str, ...] = (
    "127.0.0.1/32",
    "::1/128",
    "100.64.0.0/10",
)

_ALLOWED_LYNX_BIND_IPV4_NETWORKS = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
_ALLOWED_LYNX_BIND_IPV6_NETWORKS = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)


def parse_client_ip(host: str) -> Optional[IPAddress]:
    """Parse a raw IP address (unwrapping IPv4-mapped IPv6 and zone IDs)."""
    cleaned = str(host or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0].strip()
    try:
        parsed = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def is_loopback_host(host: str) -> bool:
    normalized = (host or "").strip().lower()
    if normalized in LOOPBACK_NAMES:
        return True
    return is_loopback_client(normalized)


def is_loopback_client(host: str) -> bool:
    parsed = parse_client_ip(host)
    if parsed is None:
        return False
    return bool(parsed.is_loopback)


def is_non_loopback_socket(server: Any) -> bool:
    """Return True when ASGI ``scope['server']`` represents a bound non-loopback IP socket."""
    if not server or not isinstance(server, (tuple, list)) or not server[0]:
        return False
    parsed = parse_client_ip(str(server[0]))
    if parsed is None:
        # Synthetic hostnames such as Starlette TestClient's ('testserver', 80)
        # do not represent a bound non-loopback socket.
        return False
    return not parsed.is_loopback


def parse_allowed_cidrs(cidrs: Iterable[str]) -> tuple[IPNetwork, ...]:
    """Parse and validate a non-empty list of CIDR strings."""
    if isinstance(cidrs, (str, bytes)):
        raise ValueError("allowed_cidrs must be an iterable of CIDR strings, not a bare string")
    networks: list[IPNetwork] = []
    for raw in cidrs:
        text = str(raw or "").strip()
        if not text:
            raise ValueError(f"invalid empty CIDR entry: {raw!r}")
        networks.append(ipaddress.ip_network(text, strict=False))
    if not networks:
        raise ValueError("allowed_cidrs must contain at least one valid CIDR")
    return tuple(networks)


def is_ip_in_cidrs(host: str, networks: Iterable[IPNetwork]) -> bool:
    """Return True iff the parsed IP address belongs to at least one CIDR network."""
    parsed = parse_client_ip(host)
    if parsed is None:
        return False
    for network in networks:
        if parsed.version == network.version and parsed in network:
            return True
    return False


def is_allowed_lynx_bind_ip(ip: IPAddress) -> bool:
    """Return True only for non-wildcard private, Tailscale CGNAT, or loopback IPs."""
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _ALLOWED_LYNX_BIND_IPV4_NETWORKS)
    return any(ip in network for network in _ALLOWED_LYNX_BIND_IPV6_NETWORKS)


def validate_lynx_bind_host(host: str) -> IPAddress:
    """Validate that a Lynx bind host is a concrete private/Tailscale/loopback IP."""
    cleaned = str(host or "").strip()
    parsed = parse_client_ip(cleaned)
    if parsed is None:
        raise ValueError(
            f"service.lynx_api.bind_host must be a valid private, Tailscale, or loopback IP address: {host!r}"
        )
    if not is_allowed_lynx_bind_ip(parsed):
        raise ValueError(
            f"refusing to bind Lynx API to non-private or wildcard host {host!r}; "
            "use a concrete Tailscale, RFC1918/ULA private, or loopback IP"
        )
    return parsed


def allow_remote_from_env() -> bool:
    return os.getenv(ALLOW_REMOTE_ENV, "").strip().lower() in _TRUE_VALUES


def validate_bind_host(host: str, *, allow_remote: bool = False) -> None:
    if allow_remote or is_loopback_host(host):
        return
    raise ValueError(
        f"refusing to bind unauthenticated portfolio service to non-loopback host {host!r}; "
        "use --allow-remote only behind an authenticated local network boundary"
    )

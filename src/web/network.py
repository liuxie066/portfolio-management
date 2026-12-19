"""Direct-socket admission policy; forwarded headers are never an identity source."""
from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
import re
from typing import Any, Mapping, Sequence

IPAddress = IPv4Address | IPv6Address
IPNetwork = IPv4Network | IPv6Network

_HOST_PATTERN = re.compile(
    r"(localhost|[0-9.]+|\[[0-9a-fA-F:.]+\]):([0-9]{1,5})",
    re.IGNORECASE,
)


def address(value: object) -> IPAddress:
    """Parse a numeric IP without scope ID, unwrapping IPv4-mapped IPv6 addresses."""
    if not isinstance(value, str) or "%" in value:
        raise ValueError("需要无 scope 的数值 IP")
    parsed = ip_address(value)
    return parsed.ipv4_mapped if parsed.version == 6 and parsed.ipv4_mapped else parsed


class NetworkPolicy:
    """Fail-closed direct-peer CIDR and socket-destination Host/Origin policy."""

    def __init__(
        self,
        listen_host: str = "127.0.0.1",
        allowed_cidrs: Sequence[str] = ("127.0.0.1/32", "::1/128"),
    ) -> None:
        self.listen_host: str = str(address(listen_host))
        if isinstance(allowed_cidrs, (str, bytes)) or not isinstance(allowed_cidrs, (list, tuple)):
            raise ValueError("allowed_cidrs 必须为 CIDR 字符串数组")
        networks: list[IPNetwork] = []
        for item in allowed_cidrs:
            if not isinstance(item, str) or "/" not in item or "%" in item:
                raise ValueError("allowed_cidrs 必须为严格 CIDR 字符串数组")
            networks.append(ip_network(item, strict=True))
        self.allowed: tuple[IPNetwork, ...] = tuple(networks)

    @property
    def loopback_only(self) -> bool:
        return address(self.listen_host).is_loopback

    def permits_peer(self, peer: object) -> bool:
        """Return True iff the direct socket peer IP matches at least one allowed CIDR."""
        if not self.allowed:
            return False
        try:
            unwrapped = address(peer)
            original = ip_address(peer)  # type: ignore[arg-type]
        except (ValueError, TypeError):
            return False
        return any(
            candidate.version == network.version and candidate in network
            for candidate in (unwrapped, original)
            for network in self.allowed
        )

    def canonical_peer_ip(self, peer: object) -> str:
        """Normalize peer IP (unwrapping ::ffff: IPv4-mapped IPv6) for rate-limit keys."""
        return str(address(peer))

    def origin(self, scope: Mapping[str, Any], headers: Any, port: int) -> str | None:
        """Validate Host against the accepted socket destination; fail closed."""
        server = scope.get("server")
        if (
            not isinstance(server, (tuple, list))
            or len(server) != 2
            or type(server[1]) is not int
            or server[1] != port
        ):
            return None
        try:
            destination = address(server[0])
        except (ValueError, TypeError):
            return None
        scheme = scope.get("scheme")
        if destination.is_unspecified or scheme not in ("http", "https"):
            return None

        hosts = headers.getlist("host")
        if len(hosts) != 1:
            return None
        host = hosts[0]
        match = _HOST_PATTERN.fullmatch(host)
        if not match or match.group(2) != str(port):
            return None

        name = match.group(1)
        if name.lower() == "localhost":
            if not destination.is_loopback:
                return None
        else:
            try:
                if name.startswith("["):
                    inner = name[1:-1]
                    if "%" in inner or ip_address(inner).version != 6:
                        return None
                if address(name.strip("[]")) != destination:
                    return None
            except ValueError:
                return None

        return f"{scheme}://{host}"

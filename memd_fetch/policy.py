"""Address policy: which URLs and IPs memd-fetch may connect to."""

from __future__ import annotations

import ipaddress
import math
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import yaml

IP = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], list[str]]

_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".localdomain", ".home.arpa")

# Never reachable, even when allowlisted.
_ALWAYS_BLOCKED = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",  # link-local, incl. cloud metadata 169.254.169.254
        "224.0.0.0/4",
        "240.0.0.0/4",
        "255.255.255.255/32",
        "::/128",
        "::1/128",
        "fe80::/10",
        "ff00::/8",
        "fd00:ec2::254/128",
    )
]


class PolicyError(Exception):
    def __init__(self, message: str, code: str = "blocked"):
        super().__init__(message)
        self.code = code


@dataclass
class Policy:
    allow_hosts: dict[str, set[int]] = field(default_factory=dict)  # host -> extra allowed ports
    allow_cidrs: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(default_factory=list)
    max_bytes: int = 10 * 1024 * 1024
    max_text_bytes: int = 1_000_000
    connect_timeout: float = 10.0
    total_timeout: float = 30.0
    max_redirects: int = 5
    # Container-local networks and gateways: never reachable (the Docker host, sibling containers).
    local_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(default_factory=list)

    def host_allowed(self, host: str) -> bool:
        return host in self.allow_hosts


def _parse_port(raw: str, entry: str) -> int:
    if not raw.isascii() or not raw.isdigit():
        raise PolicyError(f"invalid port in allow_hosts entry {entry!r}", "bad_policy")
    port = int(raw)
    if not (1 <= port <= 65535):
        raise PolicyError(f"port {port} out of range in allow_hosts entry {entry!r}", "bad_policy")
    return port


def _canonicalize_host(host: str, entry: str, *, require_ipv6: bool = False) -> str:
    if not host:
        raise PolicyError(f"empty host in allow_hosts entry {entry!r}", "bad_policy")
    if require_ipv6:
        try:
            return ipaddress.IPv6Address(host).compressed
        except ValueError:
            raise PolicyError(f"invalid IPv6 literal in allow_hosts entry {entry!r}", "bad_policy") from None
    normalized = host.strip().rstrip(".").lower()
    if not normalized:
        raise PolicyError(f"empty host in allow_hosts entry {entry!r}", "bad_policy")
    try:
        return ipaddress.IPv6Address(normalized).compressed
    except ValueError:
        return normalized


def _parse_host_entry(entry: str) -> tuple[str, int | None]:
    raw = entry
    entry = entry.strip().lower()
    if not entry:
        raise PolicyError("empty entry in allow_hosts", "bad_policy")
    if entry.startswith("["):  # [v6] or [v6]:port
        if "]" not in entry:
            raise PolicyError(f"unclosed IPv6 bracket in allow_hosts entry {raw!r}", "bad_policy")
        host_part, _, rest = entry[1:].partition("]")
        host = _canonicalize_host(host_part, raw, require_ipv6=True)
        if not rest:
            return host, None
        if not rest.startswith(":"):
            raise PolicyError(f"invalid allow_hosts entry {raw!r}", "bad_policy")
        return host, _parse_port(rest[1:], raw)
    if entry.count(":") == 1:
        host_part, port_part = entry.split(":", 1)
        return _canonicalize_host(host_part, raw), _parse_port(port_part, raw)
    if entry.count(":") > 1:
        return _canonicalize_host(entry, raw, require_ipv6=True), None
    return _canonicalize_host(entry, raw), None


def _parse_int_limit(limits: dict, key: str, default: int, *, min_value: int) -> int:
    raw = limits.get(key, default)
    if isinstance(raw, bool):
        raise PolicyError(f"limits.{key} must be an integer", "bad_policy")
    try:
        val = int(raw)
    except (ValueError, TypeError) as exc:
        raise PolicyError(f"limits.{key} must be an integer", "bad_policy") from exc
    if val < min_value:
        cmp_msg = "positive" if min_value == 1 else f">= {min_value}"
        raise PolicyError(f"limits.{key} must be {cmp_msg}", "bad_policy")
    return val


def _parse_float_limit(limits: dict, key: str, default: float) -> float:
    raw = limits.get(key, default)
    if isinstance(raw, bool):
        raise PolicyError(f"limits.{key} must be a number", "bad_policy")
    try:
        val = float(raw)
    except (ValueError, TypeError) as exc:
        raise PolicyError(f"limits.{key} must be a number", "bad_policy") from exc
    if not math.isfinite(val) or val <= 0:
        raise PolicyError(f"limits.{key} must be finite and positive", "bad_policy")
    return val


def load(path: str | Path | None, local_networks=None) -> Policy:
    data = {}
    if path and Path(path).exists():
        data = yaml.safe_load(Path(path).read_text()) or {}
    allow_hosts: dict[str, set[int]] = {}
    for entry in data.get("allow_hosts") or []:
        host, port = _parse_host_entry(str(entry))
        allow_hosts.setdefault(host, set())
        if port is not None:
            allow_hosts[host].add(port)
    limits = data.get("limits") or {}
    return Policy(
        allow_hosts=allow_hosts,
        allow_cidrs=[ipaddress.ip_network(str(c), strict=False) for c in data.get("allow_cidrs") or []],
        max_bytes=_parse_int_limit(limits, "max_bytes", 10 * 1024 * 1024, min_value=1),
        max_text_bytes=_parse_int_limit(limits, "max_text_bytes", 1_000_000, min_value=1),
        connect_timeout=_parse_float_limit(limits, "connect_timeout", 10.0),
        total_timeout=_parse_float_limit(limits, "total_timeout", 30.0),
        max_redirects=_parse_int_limit(limits, "max_redirects", 5, min_value=0),
        local_networks=list(local_networks or []),
    )


def container_networks(
    route_file: str = "/proc/net/route",
    ipv6_route_file: str = "/proc/net/ipv6_route",
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The container's own IPv4/IPv6 networks and default gateways (the Docker host), from the routing tables."""
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    try:
        lines = Path(route_file).read_text().splitlines()[1:]
    except OSError:
        lines = []
    for line in lines:
        cols = line.split()
        if len(cols) < 8:
            continue
        dest, gw, mask = (ipaddress.IPv4Address(bytes.fromhex(c)[::-1]) for c in (cols[1], cols[2], cols[7]))
        if int(dest) == 0:
            if int(gw):
                nets.append(ipaddress.ip_network(f"{gw}/32"))
        else:
            nets.append(ipaddress.ip_network(f"{dest}/{mask}", strict=False))
    try:
        v6_lines = Path(ipv6_route_file).read_text().splitlines()
    except OSError:
        v6_lines = []
    for line in v6_lines:
        cols = line.split()
        if len(cols) < 10:
            continue
        # /proc/net/ipv6_route: dest prefix_len src src_len next_hop metric ref use flags iface
        try:
            dest6 = ipaddress.IPv6Address(bytes.fromhex(cols[0]))
            prefix = int(cols[1], 16)
            gw6 = ipaddress.IPv6Address(bytes.fromhex(cols[4]))
            flags = int(cols[8], 16)
            if not (flags & 0x1) or (flags & 0x200):  # skip down (!RTF_UP) or reject (RTF_REJECT) routes
                continue
            if int(gw6) or (flags & 0x2):  # gateway route (RTF_GATEWAY): block gateway, not remote dest
                if int(gw6):
                    nets.append(ipaddress.ip_network(f"{gw6}/128"))
            elif prefix > 0 and not dest6.is_loopback and not dest6.is_multicast:
                nets.append(ipaddress.ip_network(f"{dest6}/{prefix}", strict=False))
        except ValueError:
            continue
    return nets


def system_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise PolicyError(f"cannot resolve {host}: {exc}", "dns_error") from exc
    return list(dict.fromkeys(info[4][0] for info in infos))


def check_url(policy: Policy, url: str) -> tuple[str, str, int]:
    """Validate scheme, host and port. Returns (scheme, host, port)."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise PolicyError(f"scheme {scheme or '(none)'!r} is not allowed", "bad_scheme")
    if parts.username is not None or parts.password is not None:
        raise PolicyError("URLs with credentials are not allowed", "bad_url")
    raw_host = (parts.hostname or "").lower()
    if not raw_host:
        raise PolicyError("URL has no host", "bad_url")
    try:
        host = ipaddress.IPv6Address(raw_host).compressed
        is_ip = True
    except ValueError:
        host = raw_host.rstrip(".")
        if not host:
            raise PolicyError("URL has no host", "bad_url") from None
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
    try:
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise PolicyError(f"invalid port: {exc}", "bad_url") from exc

    allowed = policy.host_allowed(host)
    if port not in (80, 443) and port not in policy.allow_hosts.get(host, set()):
        raise PolicyError(f"port {port} is not allowed (only 80 and 443 unless allowlisted with the host)", "blocked_port")
    if not is_ip and not allowed:
        if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
            raise PolicyError(f"host {host} is internal", "blocked_host")
        if "." not in host:
            raise PolicyError(f"single-label host {host} is internal", "blocked_host")
    return scheme, host, port


def check_ip(policy: Policy, host: str, ip_str: str) -> None:
    try:
        ip: IP = ipaddress.ip_address(ip_str.split("%")[0])
    except ValueError as exc:
        raise PolicyError(f"{host} resolved to invalid address {ip_str!r}", "dns_error") from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    for net in _ALWAYS_BLOCKED:
        if ip.version == net.version and ip in net:
            raise PolicyError(f"{host} resolves to {ip}, which is never allowed", "blocked_address")
    for net in policy.local_networks:
        if ip.version == net.version and ip in net:
            raise PolicyError(f"{host} resolves to {ip} on the container's own network", "blocked_address")
    if ip.is_global:
        return
    if policy.host_allowed(host):
        return
    if any(ip.version == n.version and ip in n for n in policy.allow_cidrs):
        return
    raise PolicyError(
        f"{host} resolves to internal address {ip}; add the host to allow_hosts in fetch.yaml to permit it",
        "blocked_address",
    )


def resolve_checked_all(policy: Policy, host: str, port: int, resolver: Resolver = system_resolver) -> list[str]:
    """Resolve `host`, check every address against `policy`, and return all validated IPs."""
    ips = resolver(host, port)
    if not ips:
        raise PolicyError(f"{host} has no addresses", "dns_error")
    for ip in ips:
        check_ip(policy, host, ip)
    return list(ips)


def resolve_checked(policy: Policy, host: str, port: int, resolver: Resolver = system_resolver) -> str:
    """Resolve `host` and check every address; return the first (the one to connect to)."""
    return resolve_checked_all(policy, host, port, resolver)[0]

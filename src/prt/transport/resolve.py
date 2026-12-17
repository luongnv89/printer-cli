"""Name → address lookup for a printer's host, through the system resolver (which also answers .local names)."""

from __future__ import annotations

import ipaddress
import socket


def addresses(host: str) -> list[str]:
    """The IP addresses `host` resolves to: IPv4 first, then IPv6; link-local IPv6 (fe80::) is left out.

    A self-assigned IPv4 address (169.254.x.x, a printer that got no DHCP lease) is kept: it is the one to know.

    An IP literal is returned as it is. A name that does not resolve gives an empty list.
    """
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return []
    v4: list[str] = []
    v6: list[str] = []
    for family, _, _, _, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError:
            continue
        if ip.version == 6 and ip.is_link_local:
            continue
        bucket = v4 if family == socket.AF_INET else v6
        if str(ip) not in bucket:
            bucket.append(str(ip))
    return v4 + v6

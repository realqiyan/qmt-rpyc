"""Local network environment helpers used by the server CLI."""

import ipaddress
import socket


def private_ipv4_addresses():
    addresses = set()
    try:
        infos = socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET
        )
        for info in infos:
            value = info[4][0]
            address = ipaddress.ip_address(value)
            if address.is_private and not address.is_loopback:
                addresses.add(value)
    except OSError:
        pass
    return sorted(addresses)

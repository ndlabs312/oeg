#!/usr/bin/env python3
"""Drive the OpenEdge Gate live guided setup over the GNS3 telnet serial console.

The setup is: admin name -> admin password (x2) -> LAN iface -> WAN iface ->
LAN cidr -> WAN cidr -> WAN gateway -> hostname -> activate.
"""
import re
import socket
import sys
import time

from lab_credentials import console_password

HOST = "127.0.0.1"
PORT = 5000

ADMIN = "admin"
PASSWORD = console_password()
LAN_IFACE = "0"
WAN_IFACE = "1"
LAN_CIDR = "192.168.10.1/24"
WAN_CIDR = "203.0.113.2/24"
WAN_GW = "203.0.113.1"
HOSTNAME = "oeg"


def strip_iac(b):
    return re.sub(rb"\xff[\xfb-\xfe].", b"", b)


def recv_until(s, markers, timeout=60):
    out = b""
    end = time.time() + timeout
    m = [x.encode() if isinstance(x, str) else x for x in markers]
    while time.time() < end:
        try:
            c = s.recv(65536)
            if not c:
                break
            out += c
            if any(x in out for x in m):
                break
        except socket.timeout:
            continue
    return strip_iac(out).decode(errors="replace")


def main():
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(1.0)
    # drain any pending banner
    recv_until(s, [b"New administrator name"], timeout=5)

    steps = [
        # (send, [wait-for markers])
        (ADMIN + "\n", ["Enter new UNIX password", "Retype new UNIX password", "password"]),
        (PASSWORD + "\n", ["Retype new UNIX password", "password"]),
        (PASSWORD + "\n", ["LAN interface number"]),
        (LAN_IFACE + "\n", ["WAN interface number"]),
        (WAN_IFACE + "\n", ["LAN IPv4 address/prefix"]),
        (LAN_CIDR + "\n", ["WAN IPv4 address/prefix"]),
        (WAN_CIDR + "\n", ["WAN default gateway"]),
        (WAN_GW + "\n", ["Gateway hostname"]),
        (HOSTNAME + "\n", ["Applying the gateway configuration", "Gateway is active", "Non-persistent"]),
    ]
    for send, markers in steps:
        print(f">>> send: {send!r}")
        s.sendall(send.encode())
        got = recv_until(s, markers, timeout=90)
        print(got[-1200:])
        print("-" * 60)

    # capture final activation
    got = recv_until(s, [b"Gateway is active", b"Non-persistent", b"login"], timeout=90)
    print(got[-2500:])
    s.close()
    print("\n=== SETUP COMPLETE ===")


if __name__ == "__main__":
    main()

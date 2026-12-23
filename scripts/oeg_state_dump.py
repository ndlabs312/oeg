#!/usr/bin/env python3
"""Log into the OEG admin shell over the serial console and capture firewall state.

Dumps: ip addr, ip route, nft list ruleset, systemctl status of oeg units,
and a curl of the local management API health endpoint.
"""
import re
import socket
import time

from lab_credentials import console_password

HOST = "127.0.0.1"
PORT = 5000
USER = "admin"
PASSWORD = console_password()


def strip_iac(b):
    return re.sub(rb"\xff[\xfb-\xfe].", b"", b)


class Shell:
    def __init__(self, host, port):
        self.s = socket.create_connection((host, port), timeout=5)
        self.s.settimeout(1.0)

    def recv(self, timeout=8.0):
        out = b""
        end = time.time() + timeout
        while time.time() < end:
            try:
                c = self.s.recv(65536)
                if not c:
                    break
                out += c
            except socket.timeout:
                continue
        return strip_iac(out).decode(errors="replace")

    def waitfor(self, marker, timeout=20.0):
        out = b""
        end = time.time() + timeout
        m = marker.encode()
        while time.time() < end:
            try:
                c = self.s.recv(65536)
                if not c:
                    break
                out += c
                if m in out:
                    return strip_iac(out).decode(errors="replace")
            except socket.timeout:
                continue
        return strip_iac(out).decode(errors="replace")

    def sendline(self, line):
        self.s.sendall((line + "\r").encode())

    def cmd(self, line, marker="\nadmin@", timeout=15.0):
        self.sendline(line)
        time.sleep(0.3)
        out = self.waitfor(marker, timeout)
        return out


def main():
    sh = Shell(HOST, PORT)
    time.sleep(1.0)
    sh.recv(1.0)  # drain
    sh.sendline(USER)
    sh.waitfor("Password", timeout=15)
    sh.sendline(PASSWORD)
    sh.waitfor("$", timeout=15)
    print("=== logged in as admin ===")

    for title, cmd in [
        ("ip addr", "ip addr"),
        ("ip route", "ip route"),
        ("nft list ruleset", "nft list ruleset"),
        ("sysctl forwarding", "sysctl net.ipv4.ip_forward"),
        ("oeg systemd units", "systemctl is-active oeg-configd oeg-firstboot oeg-netd oeg-deploy"),
    ]:
        out = sh.cmd(cmd, timeout=15)
        print(f"\n===== {title} =====")
        print(out)

    # API health from inside
    out = sh.cmd("curl -s http://127.0.0.1:8000/health || echo 'API not on 8000'", timeout=10)
    print("\n===== API health =====")
    print(out)

    # count nft counters after traffic (dropped packets visible)
    out = sh.cmd("nft list table inet oeg | grep -E 'counter|policy' || echo 'no counters configured'", timeout=10)
    print("\n===== nft counters =====")
    print(out)

    sh.s.close()


if __name__ == "__main__":
    main()

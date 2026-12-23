#!/usr/bin/env python3
"""Capture the actual nftables ruleset from the running OEG via sudo."""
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


class Sh:
    def __init__(self):
        self.s = socket.create_connection((HOST, PORT), timeout=5)
        self.s.settimeout(1.0)

    def waitfor(self, marker, timeout=30):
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

    def send(self, data):
        self.s.sendall(data)


def main():
    sh = Sh()
    time.sleep(1)
    sh.waitfor("", 1.0)  # drain initial
    # login
    sh.send(b"admin\r")
    sh.waitfor("Password")
    sh.send((PASSWORD + "\r").encode())
    sh.waitfor("$")

    # sudo nft list ruleset (interactive password)
    sh.send(b"sudo nft list ruleset\r")
    out = sh.waitfor("password for admin", timeout=10)
    sh.send((PASSWORD + "\r").encode())
    out = sh.waitfor("admin@oeg", timeout=30)
    print(out)

    # also net.ipv4.ip_forward via sudo sysctl
    sh.send(b"sudo sysctl net.ipv4.ip_forward\r")
    out = sh.waitfor("admin@oeg", timeout=15)
    print("===== forwarding =====")
    print(out)

    # drop counter (traffic we blocked) - nft counters were not enabled at render,
    # but capture the counters statement if present
    sh.send(b"sudo nft list ruleset | grep -c 'policy drop'\r")
    out = sh.waitfor("admin@oeg", timeout=15)
    print("===== drop policies count =====")
    print(out)

    sh.s.close()


if __name__ == "__main__":
    main()

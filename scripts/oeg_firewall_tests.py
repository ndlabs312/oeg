#!/usr/bin/env python3
"""Run live firewall demonstration tests against the OEG lab in GNS3.

Reads the VPCS console ports from the GNS3 API, then exercises:
 1. lan-pc -> oeg LAN IP (ping)         : expect SUCCESS (input established + ICMP)
 2. lan-pc -> wan-srv   (ping through) : expect SUCCESS (LAN->WAN ICMP policy + masq)
 3. wan-srv -> lan-pc   (ping)         : expect FAIL (WAN->LAN forward default drop)
 4. lan-pc -> oeg WAN IP (ping)        : expect SUCCESS (input ICMP accept any iif)
"""
import base64
import json
import re
import socket
import sys
import time
import urllib.request

from lab_credentials import gns3_password

BASE = "http://127.0.0.1:3080/v2"
USER = "admin"
PW = gns3_password()
PROJECT = "oeg-firewall-demo"


def req(method, path, body=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Authorization", "Basic " + base64.b64encode(f"{USER}:{PW}".encode()).decode())
    if data:
        r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, timeout=30) as resp:
        txt = resp.read().decode()
        return json.loads(txt) if txt else {}


def strip_iac(b):
    return re.sub(rb"\xff[\xfb-\xfe].", b"", b)


def get_node(name):
    for p in req("GET", "/projects"):
        if p["name"] == PROJECT:
            pid = p["project_id"]
            for n in req("GET", f"/projects/{pid}/nodes"):
                if n["name"] == name:
                    return n
    raise RuntimeError(f"node {name} not found")


def vpcs_run(name, cmds, wait=6.0):
    node = get_node(name)
    host = node.get("console_host") or "127.0.0.1"
    port = node["console"]
    s = socket.create_connection((host, port), timeout=5)
    s.settimeout(1.0)
    time.sleep(1.2)
    try:
        s.recv(65536)
    except socket.timeout:
        pass
    out = b""
    for cmd in cmds:
        s.sendall((cmd + "\r\n").encode())
    end = time.time() + wait
    while time.time() < end:
        try:
            c = s.recv(65536)
            if not c:
                break
            out += c
        except socket.timeout:
            continue
    s.close()
    return strip_iac(out).decode(errors="replace")


def ping_summary(text, target_ip):
    """Return a short verdict line from VPCS ping output."""
    lines = [l for l in text.splitlines() if l.strip()]
    # VPCS ping success lines look like: 84 bytes from 192.168.10.1 icmp_seq=1 ttl=64 time=...
    hits = [l for l in lines if "bytes from" in l and target_ip in l]
    if hits and "unreachable" not in text:
        seqs = sorted({int(m.group(1)) for l in hits if (m := re.search(r"icmp_seq=(\d+)", l))})
        return f"SUCCESS ({len(hits)} replies, seqs {seqs})"
    # timeouts: "... timeout" or "no answer"
    if "timeout" in text.lower() or "no answer" in text.lower() or "unreachable" in text.lower():
        return "BLOCKED (no reply / unreachable)"
    return "INCONCLUSIVE"


def main():
    results = {}

    print("=" * 70)
    print("TEST 1: lan-pc (192.168.10.10) -> OEG LAN IP (192.168.10.1)")
    out = vpcs_run("lan-pc", ["ping 192.168.10.1 -c 3"], wait=10)
    results["lan->oeg-lan"] = ping_summary(out, "192.168.10.1")
    print(f"  => {results['lan->oeg-lan']}")
    print(f"  raw: {[l for l in out.splitlines() if 'bytes from' in l or 'timeout' in l.lower()][:5]}")

    print("=" * 70)
    print("TEST 2: lan-pc -> wan-srv (203.0.113.1) through the firewall (LAN->WAN ICMP + masquerade)")
    out = vpcs_run("lan-pc", ["ping 203.0.113.1 -c 3"], wait=12)
    results["lan->wan"] = ping_summary(out, "203.0.113.1")
    print(f"  => {results['lan->wan']}")
    print(f"  raw: {[l for l in out.splitlines() if 'bytes from' in l or 'timeout' in l.lower()][:5]}")

    print("=" * 70)
    print("TEST 3: wan-srv (203.0.113.1) -> lan-pc (192.168.10.10): unsolicited WAN->LAN")
    out = vpcs_run("wan-srv", ["ping 192.168.10.10 -c 3"], wait=12)
    results["wan->lan"] = ping_summary(out, "192.168.10.10")
    print(f"  => {results['wan->lan']}")
    print(f"  raw: {[l for l in out.splitlines() if 'bytes from' in l or 'timeout' in l.lower()][:5]}")

    print("=" * 70)
    print("TEST 4: lan-pc -> OEG WAN IP (203.0.113.2): input ICMP accepted on the WAN interface")
    out = vpcs_run("lan-pc", ["ping 203.0.113.2 -c 3"], wait=12)
    results["lan->oeg-wan"] = ping_summary(out, "203.0.113.2")
    print(f"  => {results['lan->oeg-wan']}")
    print(f"  raw: {[l for l in out.splitlines() if 'bytes from' in l or 'timeout' in l.lower()][:5]}")

    print("=" * 70)
    print(json.dumps(results, indent=2))
    return results


if __name__ == "__main__":
    main()

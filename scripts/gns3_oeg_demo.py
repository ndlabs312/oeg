#!/usr/bin/env python3
"""Build and drive an OpenEdge Gate firewall demo topology in GNS3 2.2.

Topology:
  lan-pc (VPCS)   192.168.10.10/24  gw 192.168.10.1   -- lan-sw -- OEG eth0 (LAN 192.168.10.1/24)
  wan-srv (VPCS)  203.0.113.1/24                       -- wan-sw -- OEG eth1 (WAN 203.0.113.2/24, gw 203.0.113.1)

The OEG node boots the live ISO; the operator drives the guided setup over the
telnet serial console (separate step). This script only builds/links/starts nodes
and assigns VPCS addresses.

Usage:
  python3 gns3_oeg_demo.py build      # create project, nodes, links
  python3 gns3_oeg_demo.py start      # start everything, assign VPCS ip
  python3 gns3_oeg_demo.py status     # dump node status + console ports
"""
import base64
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.request

from lab_credentials import gns3_password

BASE = "http://127.0.0.1:3080/v2"
USER = "admin"
PW = gns3_password()

OEG_TEMPLATE = "a65fafae-9d46-49e9-a0a2-fafc358f8963"
PROJECT_NAME = "oeg-firewall-demo"


def req(method, path, body=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Authorization", "Basic " + base64.b64encode(f"{USER}:{PW}".encode()).decode())
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            txt = resp.read().decode()
            return json.loads(txt) if txt else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        raise RuntimeError(f"{method} {path} -> {e.code}: {detail}")


def find_template(template_type, name=None):
    for t in req("GET", "/templates"):
        if t.get("template_type") == template_type and (name is None or t.get("name") == name):
            return t
    raise RuntimeError(f"template not found: {template_type} {name}")


def get_project(name):
    for p in req("GET", "/projects"):
        if p.get("name") == name:
            return p
    return None


def get_nodes(pid):
    return req("GET", f"/projects/{pid}/nodes")


def node_by_name(pid, name):
    for n in get_nodes(pid):
        if n["name"] == name:
            return n
    raise RuntimeError(f"node not found: {name}")


def build(pid):
    qemu = find_template("qemu", "OpenEdge Gate (live ISO)")
    vpcs = find_template("vpcs")
    switch = find_template("ethernet_switch")

    existing = {n["name"] for n in get_nodes(pid)}
    created = {}

    def ensure(template, name, x, y):
        if name in existing:
            n = node_by_name(pid, name)
            print(f"[node] {name} already exists: {n['node_id']}")
            created[name] = n
            return n
        n = req("POST", f"/projects/{pid}/templates/{template['template_id']}",
                {"name": name, "x": x, "y": y, "compute_id": "local"})
        created[name] = n
        print(f"[node] {name}: {n['node_id']}")
        return n

    ensure(qemu, "oeg-gw", -300, -200)
    ensure(vpcs, "lan-pc", -550, -300)
    ensure(vpcs, "wan-srv", 150, -100)
    ensure(switch, "lan-sw", -420, -80)
    ensure(switch, "wan-sw", 30, -80)

    # links (adapter numbers: OEG eth0 = 0/0, eth1 = 1/0)
    links = [
        # OEG eth0 <-> lan-sw port0
        ([("oeg-gw", 0, 0), ("lan-sw", 0, 0)],),
        # lan-sw port1 <-> lan-pc
        ([("lan-sw", 0, 1), ("lan-pc", 0, 0)],),
        # OEG eth1 <-> wan-sw port0
        ([("oeg-gw", 1, 0), ("wan-sw", 0, 0)],),
        # wan-sw port1 <-> wan-srv
        ([("wan-sw", 0, 1), ("wan-srv", 0, 0)],),
    ]
    existing_links = req("GET", f"/projects/{pid}/links")
    for (group,) in links:
        a_name, a_ad, a_pt = group[0]
        b_name, b_ad, b_pt = group[1]
        a = node_by_name(pid, a_name)
        b = node_by_name(pid, b_name)
        body = {"nodes": [
            {"node_id": a["node_id"], "adapter_number": a_ad, "port_number": a_pt},
            {"node_id": b["node_id"], "adapter_number": b_ad, "port_number": b_pt},
        ]}
        # skip if link already present
        if any({n["node_id"] for n in l["nodes"]} == {a["node_id"], b["node_id"]}
               for l in existing_links):
            print(f"[link] {a_name} <-> {b_name} already present")
            continue
        req("POST", f"/projects/{pid}/links", body)
        print(f"[link] {a_name}({a_ad}/{a_pt}) <-> {b_name}({b_ad}/{b_pt})")

    return created


def vpcs_session(node):
    host = node["console_host"] or "127.0.0.1"
    port = node["console"]
    s = socket.create_connection((host, port), timeout=5)
    s.settimeout(1.0)
    return s


def vpcs_cmd(s, cmd, wait=2.0):
    s.sendall((cmd + "\r\n").encode())
    out = b""
    end = time.time() + wait
    while time.time() < end:
        try:
            chunk = s.recv(4096)
            if not chunk:
                break
            out += chunk
        except socket.timeout:
            continue
    return out.decode(errors="replace")


def strip_iac(data):
    return re.sub(rb"\xff[\xfb-\xfe].", b"", data)


def start(pid):
    for n in get_nodes(pid):
        nid = n["node_id"]
        status = n.get("status")
        if status != "started":
            req("POST", f"/projects/{pid}/nodes/{nid}/start")
            print(f"[start] {n['name']} start requested")
        else:
            print(f"[start] {n['name']} already started")

    time.sleep(5)

    # assign VPCS addresses
    import socket as _sock
    for name, ip, gw in (("lan-pc", "192.168.10.10", "192.168.10.1"),
                         ("wan-srv", "203.0.113.1", None)):
        node = node_by_name(pid, name)
        n = req("GET", f"/projects/{pid}/nodes/{node['node_id']}")
        if n.get("status") != "started":
            print(f"[vpcs] {name} not started yet, skipping ip")
            continue
        s = vpcs_session(n)
        time.sleep(1.5)
        banner = strip_iac(s.recv(4096))
        vpcs_cmd(s, "ip " + ip + "/24")
        if gw:
            vpcs_cmd(s, "ip " + ip + "/24 " + gw)
        print(f"[vpcs] {name}: ip set to {ip}/24 (gw {gw})")
        s.close()


def status(pid):
    for n in get_nodes(pid):
        print(f"{n['name']:<10} status={n.get('status'):<9} console={n.get('console_host')}:{n.get('console')} type={n.get('console_type')}")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    cmd = sys.argv[1]
    project = get_project(PROJECT_NAME)
    if project is None and cmd == "build":
        project = req("POST", "/projects", {"name": PROJECT_NAME})
        print(f"[project] created {PROJECT_NAME} ({project['project_id']})")
    if project is None:
        print(f"project {PROJECT_NAME} not found; run 'build' first")
        sys.exit(1)
    pid = project["project_id"]
    req("POST", f"/projects/{pid}/open")

    if cmd == "build":
        build(pid)
    elif cmd == "start":
        start(pid)
    elif cmd == "status":
        status(pid)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()

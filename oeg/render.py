"""Render appliance config into per-subsystem native config text.

Everything here produces standard, documented configurations for upstream
components (nftables, FRR, strongSwan) so the output can be reviewed by anyone and
validated by the tools themselves. No vendor syntax is reproduced.
"""
from __future__ import annotations

import ipaddress


class RenderError(RuntimeError):
    pass


def _norm(net: str) -> str:
    return str(ipaddress.ip_network(net, strict=False))


def _iface_addresses(doc: dict) -> dict[str, str]:
    """Map interface names to normalized addresses with prefixes."""
    out = {}
    for iface in doc.get("interfaces") or []:
        addr, prefix = iface.get("address"), iface.get("prefix")
        if not addr or addr.startswith("0."):
            continue
        out[iface["name"]] = str(ipaddress.ip_interface(f"{addr}/{prefix}"))
    return out


def _tunnel_endpoints(doc: dict) -> tuple[dict, dict]:
    addrs = _iface_addresses(doc)
    local = {}
    for tunnel in (doc.get("vpn") or {}).get("tunnels") or []:
        ip = str(ipaddress.ip_address(tunnel["local"]))
        matches = [v for v in addrs.values() if v.split("/")[0] == ip]
        if not matches:
            raise RenderError(
                f"tunnel {tunnel['name']!r}: local address {ip} does not belong to any "
                f"configured interface ({', '.join(addrs) or 'none configured'})"
            )
        local[tunnel["name"]] = matches[0]
    return addrs, local


def nftables(doc: dict) -> str:
    """Render firewall zones/policies/interface addressing as an nftables ruleset."""
    lines = ["table inet oeg {", "  # interfaces are members of zones; traffic is filtered on zones"]
    devices = {iface["name"]: iface["device"] for iface in doc.get("interfaces") or []}
    zone_names = set()
    for zone in (doc.get("firewall") or {}).get("zones") or []:
        zone_names.add(zone["name"])
        iface_list = ", ".join(f'"{device}"' for device in dict.fromkeys(
            devices[name] for name in zone["interfaces"]
        ))
        lines.append(f"  set zone_{zone['name'].replace('-', '_')} {{ type ifname; elements = {{ {iface_list} }} }}")
    lines.append("")
    lines.append("  chain input {")
    lines.append("    type filter hook input priority filter; policy drop;")
    lines.append("    iifname \"lo\" accept")
    lines.append("    ct state established,related accept")
    lines.append("    ip protocol icmp accept")
    lines.append("    ip6 nexthdr icmpv6 accept")
    # SSH is a management service, not a forwarded service. Keep it reachable
    # from the inside zone while the default input policy protects the host and
    # WAN-facing address. The API remains loopback-only by design.
    if "lan" in zone_names:
        lines.append("    iifname @zone_lan tcp dport 22 accept")
    lines.append("  }")
    lines.append("")
    lines.append("  chain forward {")
    lines.append("    type filter hook forward priority filter; policy drop;")
    lines.append("    ct state established,related accept")
    for pol in (doc.get("firewall") or {}).get("policies") or []:
        src = f"zone_{pol['from'].replace('-', '_')}"
        dst = f"zone_{pol['to'].replace('-', '_')}"
        base = f"iifname @{src} oifname @{dst}"
        services = pol.get("services") or []
        if not services or pol["action"] != "accept":
            verb = {"accept": "accept", "drop": "drop", "reject": "reject"}[pol["action"]]
            lines.append(f"    # {pol['name']}")
            lines.append(f"    {base} {verb}")
            continue
        lines.append(f"    # {pol['name']}")
        for svc in services:
            proto = svc.get("proto", "any")
            parts = [base]
            if proto in ("tcp", "udp"):
                ports = []
                if "port" in svc:
                    ports = [svc["port"]]
                elif "ports" in svc:
                    ports = list(svc["ports"])
                if ports:
                    parts.append(f"{proto} dport {{ {', '.join(str(p) for p in ports)} }}")
                else:
                    parts.append(f"meta l4proto {proto}")
            elif proto == "icmp":
                parts.append("meta l4proto icmp")
            for key, direction in (("src", "saddr"), ("dst", "daddr")):
                if key in svc:
                    network = ipaddress.ip_network(svc[key], strict=False)
                    family = "ip" if network.version == 4 else "ip6"
                    parts.append(f"{family} {direction} {network}")
            parts.append("accept")
            lines.append("    " + " ".join(parts))
    lines.append("  }")
    lines.append("")
    lines.append("  chain output {")
    lines.append("    type filter hook output priority filter; policy accept;")
    lines.append("  }")
    lines.append("}")
    nat_rules = (doc.get("firewall") or {}).get("nat") or []
    if nat_rules:
        lines.append("")
        lines.append("table ip oeg_nat {")
        lines.append("  chain postrouting {")
        lines.append("    type nat hook postrouting priority srcnat; policy accept;")
        for rule in nat_rules:
            src_devices = [devices[name] for zone in (doc.get("firewall") or {}).get("zones") or []
                           if zone["name"] == rule["from"] for name in zone["interfaces"]]
            dst_devices = [devices[name] for zone in (doc.get("firewall") or {}).get("zones") or []
                           if zone["name"] == rule["to"] for name in zone["interfaces"]]
            src = "{ " + ", ".join(f'"{device}"' for device in dict.fromkeys(src_devices)) + " }"
            dst = "{ " + ", ".join(f'"{device}"' for device in dict.fromkeys(dst_devices)) + " }"
            lines.append(f"    iifname {src} oifname {dst} masquerade")
        lines.append("  }")
        lines.append("}")
    return "\n".join(lines) + "\n"


def frr(doc: dict) -> str | None:
    """Render BGP config for FRR, or None when BGP is not configured."""
    bgp = (doc.get("routing") or {}).get("bgp")
    if not bgp:
        return None
    lines = [
        "frr defaults traditional",
        f"hostname {doc.get('system', {}).get('hostname', 'oeg')}",
        "service integrated-vtysh-config",
        "!",
    ]
    router_id = bgp.get("router_id")
    lines.append(f"router bgp {bgp['asn']}")
    if router_id:
        lines.append(f" bgp router-id {router_id}")
    for peer in bgp.get("peers") or []:
        lines.append(f" neighbor {peer['address']} remote-as {peer['asn']}")
        lines.append(f" neighbor {peer['address']} description lab-peer-as{peer['asn']}")
        for net in peer.get("networks") or []:
            lines.append(f" neighbor {peer['address']} prefix-list PFX-{peer['asn']} in")
    if bgp.get("advertise") or any(p.get("networks") for p in bgp.get("peers") or []):
        lines.append(" address-family ipv4 unicast")
        for net in bgp.get("advertise") or []:
            lines.append(f"  network {_norm(net)}")
        lines.append(" exit-address-family")
    for peer in bgp.get("peers") or []:
        if peer.get("networks"):
            lines.append(f"ip prefix-list PFX-{peer['asn']} permit {_norm(peer['networks'][0])} le 32")
            for extra in peer["networks"][1:]:
                lines.append(f"ip prefix-list PFX-{peer['asn']} permit {_norm(extra)} le 32")
    lines.append("!")
    return "\n".join(lines) + "\n"


def strongswan(doc: dict, secrets_file: str = "/etc/oeg/swanctl/secrets.yaml") -> str:
    """Render swanctl.conf for the configured tunnels.

    hub   : responder, accepts all spokes, pushes its local subnets
    spoke : initiator towards the hub, requests any/any inside the tunnel so the
            hub decides reachability (this is the ADVPN-shaped behaviour we want)
    mesh  : initiator + responder between named peers
    """
    vpn = doc.get("vpn") or {}
    _, local_if = _tunnel_endpoints(doc)
    lines = ["connections {"]
    for tunnel in vpn.get("tunnels") or []:
        subs = tunnel.get("subnets") or []
        kind = tunnel["type"]
        local_ts = ",".join(_norm(s["local"]) for s in subs)
        remote_nets = [ipaddress.ip_network(s["remote"], strict=False) for s in subs]
        if kind == "spoke":
            defaults = {4: "0.0.0.0/0", 6: "::/0"}
            remote_ts = ",".join(defaults[version] for version in sorted({n.version for n in remote_nets}))
        else:
            remote_ts = ",".join(map(str, remote_nets))
        local_address = local_if[tunnel["name"]]
        if kind != "hub":
            local_address = str(ipaddress.ip_interface(local_address).ip)
        lines.append(f"  {tunnel['name']} {{")
        lines.append(f"    local_addrs = {local_address}")
        if kind in ("spoke", "mesh"):
            lines.append(f"    remote_addrs = {ipaddress.ip_address(tunnel['remote'])}")
        lines.append(f"    local {{ auth = psk  }}")
        if tunnel.get("type") == "hub":
            lines.append("    remote { auth = psk  }")
        lines.append("    children {")
        lines.append(f"      {tunnel['name']}-v4 {{")
        lines.append(f"        local_ts = {local_ts}")
        lines.append(f"        remote_ts = {remote_ts}")
        lines.append("        dpd_action = restart")
        lines.append("        start_action = start")
        lines.append("      }")
        lines.append("    }")
        lines.append("    version = 2")
        lines.append("  }")
    lines.append("}")
    lines.append("")
    lines.append(f"# PSKs: see {secrets_file} (provisioned by oegd-iked, mode 0600)")
    return "\n".join(lines) + "\n"

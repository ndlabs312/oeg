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
    # `nft -f` appends to an existing table, so replace OEG's own tables in the
    # same transaction. Declaring first makes the delete safe on a first load;
    # oeg_nat is dropped even when no NAT rule remains. Other tables are kept.
    lines = ["table inet oeg", "delete table inet oeg",
             "table ip oeg_nat", "delete table ip oeg_nat", "",
             "table inet oeg {", "  # interfaces are members of zones; traffic is filtered on zones"]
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
    lines.append("    iifname \"lo\" counter accept")
    lines.append("    ct state established,related counter accept")
    lines.append("    ip protocol icmp counter accept")
    lines.append("    ip6 nexthdr icmpv6 counter accept")
    # SSH is a management service, not a forwarded service. Keep it reachable
    # from the inside zone while the default input policy protects the host and
    # WAN-facing address. The API remains loopback-only by design.
    if "lan" in zone_names:
        lines.append("    iifname @zone_lan counter tcp dport 22 accept")
        if ((doc.get("dhcp") or {}).get("scopes") or doc.get("dns")):
            lines.append("    iifname @zone_lan counter udp dport { 53, 67, 547 } accept")
            lines.append("    iifname @zone_lan counter tcp dport 53 accept")
        if (doc.get("diagnostics") or {}).get("tftp"):
            lines.append("    iifname @zone_lan counter udp dport 69 accept")
    lines.append("  }")
    lines.append("")
    lines.append("  chain forward {")
    lines.append("    type filter hook forward priority filter; policy drop;")
    lines.append("    ct state established,related counter accept")
    for pol in (doc.get("firewall") or {}).get("policies") or []:
        src = f"zone_{pol['from'].replace('-', '_')}"
        dst = f"zone_{pol['to'].replace('-', '_')}"
        base = f"iifname @{src} oifname @{dst}"
        services = pol.get("services") or []
        if not services or pol["action"] != "accept":
            verb = {"accept": "accept", "drop": "drop", "reject": "reject"}[pol["action"]]
            lines.append(f"    # {pol['name']}")
            lines.append(f"    {base} counter {verb}")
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
            parts.insert(1, "counter")
            parts.append("accept")
            lines.append("    " + " ".join(parts))
    lines.append("    counter drop")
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


def _dnsmasq_lease(value) -> str:
    return str(value) if value is not None else "12h"


def dnsmasq(doc: dict) -> str | None:
    """Render the shared dnsmasq configuration for DHCP, RA, and DNS.

    DHCP scopes use a tag per OEG scope so router/DNS options do not leak
    between scopes. ``interface=`` always contains the Linux device from the
    interface map, never the logical OEG interface name. IPv6 scopes use
    dnsmasq's constructor-based router advertisements and RDNSS; they do not
    receive an IPv4 ``option:router`` setting.
    """
    dhcp = doc.get("dhcp")
    dns = doc.get("dns")
    tftp = (doc.get("diagnostics") or {}).get("tftp")
    if dhcp is None and dns is None and not tftp:
        return None
    if not isinstance(dhcp, dict):
        dhcp = {}
    if not isinstance(dns, dict):
        dns = {}

    lines = [
        "# Emitted by oeg; do not edit. Managed by oeg-deploy.",
        "domain-needed",
        "bogus-priv",
    ]
    devices = {iface["name"]: iface["device"] for iface in doc.get("interfaces") or []}
    bound_devices = []
    scopes = dhcp.get("scopes") or []
    seen_interfaces: dict[str, int] = {}
    has_ipv6 = False
    for scope in scopes:
        interface = scope["interface"]
        device = devices.get(interface, interface)
        if device not in bound_devices:
            bound_devices.append(device)
        seen_interfaces[interface] = seen_interfaces.get(interface, 0) + 1
        ordinal = seen_interfaces[interface]
        tag = interface if ordinal == 1 else f"{interface}-{ordinal}"
        start, end = scope["range"]
        start_ip = ipaddress.ip_address(start)
        if start_ip.version == 6:
            has_ipv6 = True
            lines.append(f"dhcp-range=tag:{tag},::,constructor:{device},ra-stateless")
        else:
            lines.append(
                f"dhcp-range=tag:{tag},{start},{end},{_dnsmasq_lease(scope.get('lease'))}"
            )
            if scope.get("gateway") is not None:
                lines.append(f"dhcp-option=tag:{tag},option:router,{scope['gateway']}")
        for server in scope.get("dns") or []:
            option = "option6:dns-server" if start_ip.version == 6 else "option:dns-server"
            lines.append(f"dhcp-option=tag:{tag},{option},{server}")
        for reservation in scope.get("reservations") or []:
            lines.append(f"dhcp-host={reservation['mac']},{reservation['address']}")
        if scope.get("domain"):
            lines.append(f"dhcp-option=tag:{tag},option:domain-name,{scope['domain']}")

    if has_ipv6:
        lines.append("enable-ra")

    for forwarder in dns.get("forwarders") or []:
        lines.append(f"server={forwarder}")
    local_domain = dns.get("local_domain")
    if local_domain:
        lines.append(f"domain={local_domain}")
        lines.append(f"local=/{local_domain}/")
    for record in dns.get("records") or []:
        name = record["name"]
        qualified = f"{name}.{local_domain}" if local_domain else name
        if record["type"] in ("A", "AAAA"):
            lines.append(f"address=/{qualified}/{record['value']}")
        else:
            lines.append(f"cname={qualified},{record['value']}")

    for device in bound_devices:
        lines.append(f"interface={device}")

    if tftp:
        tftp_root = tftp.get("root", "/srv/tftp")
        lines.append("enable-tftp")
        lines.append(f"tftp-root={tftp_root}")
    return "\n".join(lines) + "\n"


def snmp(doc: dict) -> str | None:
    """Render an snmpd.conf fragment with manager source restrictions."""
    config = (doc.get("monitoring") or {}).get("snmp")
    if not config:
        return None
    lines = ["# Emitted by oeg; do not edit. Managed by oeg-deploy."]
    managers = config.get("managers") or []
    if managers:
        for manager in managers:
            lines.append(f"rocommunity {config['community']} {manager}")
    else:
        lines.append(f"rocommunity {config['community']}")
    if config.get("location"):
        lines.append(f"syslocation {config['location']}")
    return "\n".join(lines) + "\n"


def sflow(doc: dict) -> str | None:
    """Render the documented hsflowd configuration format.

    OEG uses hsflowd as the host sFlow agent; the collector and sampling
    values are intentionally kept to the small Tier 1 schema surface.
    """
    config = (doc.get("monitoring") or {}).get("sflow")
    if not config:
        return None
    lines = [
        "# Emitted by oeg; do not edit. Managed by oeg-deploy.",
        "sflow {",
        f"  sampling = {config.get('sampling', 1024)}",
        "  polling = 30",
        "  collector {",
        f"    ip = {config['collector']}",
        f"    udpport = {config.get('port', 6343)}",
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def chrony(doc: dict) -> str | None:
    """Render chrony sources from ``system.ntp``."""
    servers = (doc.get("system") or {}).get("ntp")
    if not servers:
        return None
    lines = ["# Emitted by oeg; do not edit. Managed by oeg-deploy."]
    lines.extend(f"server {server} iburst" for server in servers)
    lines.append("driftfile /var/lib/chrony/drift")
    return "\n".join(lines) + "\n"


def frr(doc: dict) -> str | None:
    """Render FRR config for the configured routing protocols, or None when no
    routing protocol (BGP/OSPF/BFD) is configured."""
    routing = doc.get("routing") or {}
    bgp = routing.get("bgp")
    ospf = routing.get("ospf")
    bfd = routing.get("bfd")
    if not bgp and not ospf and not bfd:
        return None
    lines = [
        "frr defaults traditional",
        f"hostname {doc.get('system', {}).get('hostname', 'oeg')}",
        "service integrated-vtysh-config",
        "!",
    ]
    if bgp:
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
    if ospf:
        lines.append("router ospf")
        for area in ospf.get("areas") or []:
            for net in area.get("networks") or []:
                lines.append(f" network {_norm(net)} area {area['id']}")
        lines.append("!")
    if bfd:
        lines.append("bfd")
        for peer in bfd.get("peers") or []:
            lines.append(f" peer {peer['address']}")
        lines.append("!")
    lines.append("!")
    return "\n".join(lines) + "\n"


def keepalived(doc: dict) -> str | None:
    """Render keepalived.conf for the configured VRRP instances, or None when no
    ``ha.vrrp`` is configured."""
    vrrp = (doc.get("ha") or {}).get("vrrp")
    if not vrrp:
        return None
    devices = {iface["name"]: iface["device"] for iface in doc.get("interfaces") or []}
    lines = [
        "# Emitted by oeg; do not edit. Managed by oeg-deploy.",
    ]
    for inst in vrrp:
        lines.append(f"vrrp_instance {inst['interface']} {{")
        lines.append(f"  state MASTER")
        lines.append(f"  interface {devices[inst['interface']]}")
        lines.append(f"  virtual_router_id {inst['vrid']}")
        lines.append(f"  priority {inst['priority']}")
        lines.append("  advert_int 1")
        lines.append("  authentication {")
        lines.append("    auth_type PASS")
        lines.append('    auth_pass oeg-vrrp')
        lines.append("  }")
        lines.append(f"  virtual_ipaddress {{")
        lines.append(f"    {inst['virtual_address']}")
        lines.append("  }")
        lines.append("}")
    return "\n".join(lines) + "\n"


def strongswan(doc: dict, secrets_file: str = "/etc/oeg/swanctl/secrets.yaml") -> str:
    """Render swanctl.conf for the configured tunnels.

    hub   : responder, accepts all spokes, pushes its local subnets
    spoke : initiator towards the hub, requests any/any inside the tunnel so the
            hub decides reachability (this is the ADVPN-shaped behaviour we want)
    mesh  : initiator + responder between named peers

    Authentication: PSK by default. When ``vpn.ca`` carries certificate/key
    material (``cert``, ``node_cert``, ``node_key`` paths), the connection is
    rendered with ``auth = pubkey`` and the x509 material is referenced so that
    the deploy step can place it under /etc/swanctl/{x509ca,x509,private}.
    """
    vpn = doc.get("vpn") or {}
    ca = vpn.get("ca") or {}
    use_pubkey = bool(ca.get("cert") and ca.get("node_cert") and ca.get("node_key"))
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
        if use_pubkey:
            lines.append("    local { auth = pubkey, certs = node.crt }")
            if tunnel.get("type") == "hub":
                lines.append("    remote { auth = pubkey, cacerts = ca.crt }")
        else:
            lines.append("    local { auth = psk  }")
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
    if use_pubkey:
        lines.append("# Certificate material: see deploy step (placed under /etc/swanctl/x509*).")
    else:
        lines.append(f"# PSKs: see {secrets_file} (provisioned by oegd-iked, mode 0600)")
    return "\n".join(lines) + "\n"

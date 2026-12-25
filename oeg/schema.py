"""Declarative object model for OpenEdge Gate.

Our own schema. Objects are plain dicts validated against a small hand-written
rule set (no external dependency) so the daemon has no third-party install
requirement on the appliance.

Top-level document shape:

    {
      "system":  {"hostname": str, "timezone": str},
      "interfaces": [{"name","device","address","prefix","role","wan"?}],
      "routes": [{"dst","via","iface","metric"?}],
      "firewall": {"zones":[{"name","interfaces"}],
                   "policies":[{"name","from","to","action","services"?}]},
      "vpn": {"ca": {...}, "tunnels":[{"name","local","remote","psk"?,
                                    "subnets":[{"local","remote"}],
                                    "type":"hub"|"spoke"|"mesh"}]},
      "routing": {"bgp": {...} | null},
      "logging": {"syslog":[{"host","port","proto"}], "flows": {...} | null}
    }
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)
DNSMASQ_LEASE_RE = re.compile(r"^[0-9]+[smhdw]?$|^infinite$")
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
DNS_RECORD_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


class SchemaError(ValueError):
    """Raised with a list of human-readable problems, all at once."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def _name(value, where, problems):
    if not isinstance(value, str) or not NAME_RE.match(value):
        problems.append(f"{where}: name must match {NAME_RE.pattern!r}, got {value!r}")
    return value


def _ip(value, where, problems, version=None):
    try:
        addr = ipaddress.ip_address(value)
    except (TypeError, ValueError):
        problems.append(f"{where}: not an IP address: {value!r}")
        return None
    if version and addr.version != version:
        problems.append(f"{where}: expected IPv{version}, got IPv{addr.version}")
    return addr


def _network(value, where, problems, version=None):
    try:
        net = ipaddress.ip_network(value, strict=False)
    except (TypeError, ValueError):
        problems.append(f"{where}: not a network: {value!r}")
        return None
    if version and net.version != version:
        problems.append(f"{where}: expected IPv{version} network, got IPv{net.version}")
    return net


def _port(value, where, problems):
    if not isinstance(value, int) or not 1 <= value <= 65535:
        problems.append(f"{where}: port out of range: {value!r}")


def _list_of(doc, key, where, problems):
    value = doc.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list):
        location = f"{where}.{key}" if where else key
        problems.append(f"{location}: must be a list")
        return []
    return value


def _object(value, where, problems):
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{where}: must be an object")
        return {}
    return value


def validate(doc: dict) -> dict:
    """Return the document unchanged if valid; raise SchemaError otherwise."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        raise SchemaError(["root: document must be an object"])

    system = _object(doc.get("system"), "system", problems)
    host = system.get("hostname")
    if not isinstance(host, str) or not HOSTNAME_RE.match(host):
        problems.append(f"system.hostname: invalid hostname {host!r}")
    if "ntp" in system:
        ntp = _list_of(system, "ntp", "system", problems)
        for i, server in enumerate(ntp):
            w = f"system.ntp[{i}]"
            if not isinstance(server, str):
                problems.append(f"{w}: must be an IP address or hostname")
                continue
            try:
                ipaddress.ip_address(server)
            except ValueError:
                if not DOMAIN_RE.match(server):
                    problems.append(f"{w}: invalid IP address or hostname {server!r}")

    iface_names: dict[str, dict] = {}
    for i, iface in enumerate(_list_of(doc, "interfaces", "", problems)):
        w = f"interfaces[{i}]"
        if not isinstance(iface, dict):
            problems.append(f"{w}: must be an object")
            continue
        name = iface.get("name")
        _name(name, w, problems)
        if isinstance(name, str):
            if name in iface_names:
                problems.append(f"{w}: duplicate interface name {name!r}")
            iface_names[name] = iface
        dev = iface.get("device")
        if not isinstance(dev, str) or not re.match(r"^(eth|ens|eno|enp|bond|vlan|tun|virbr)[0-9a-z.:_-]*$",
                                                   dev or ""):
            problems.append(f"{w}.device: unexpected device name {dev!r}")
        address = _ip(iface.get("address"), f"{w}.address", problems)
        prefix = iface.get("prefix")
        max_prefix = address.max_prefixlen if address is not None else 128
        if type(prefix) is not int or not 0 <= prefix <= max_prefix:
            problems.append(f"{w}.prefix: invalid prefix length {prefix!r}")
        if iface.get("role") not in ("lan", "wan", "dmz"):
            problems.append(f"{w}.role: must be one of lan/wan/dmz, got {iface.get('role')!r}")
        if iface.get("role") == "wan" and "address" in iface:
            addr = iface.get("address")
            if isinstance(addr, str) and addr.startswith("0."):
                pass  # DHCP handled by the platform layer

    warnings: list[str] = []
    if not iface_names:
        warnings.append("interfaces: at least one interface is required")

    dhcp = _object(doc.get("dhcp"), "dhcp", problems)
    dhcp_scopes = _list_of(dhcp, "scopes", "dhcp", problems)
    scope_ranges: list[tuple[str, object, object, str]] = []
    for i, scope in enumerate(dhcp_scopes):
        w = f"dhcp.scopes[{i}]"
        if not isinstance(scope, dict):
            problems.append(f"{w}: must be an object")
            continue
        interface = scope.get("interface")
        _name(interface, f"{w}.interface", problems)
        iface = iface_names.get(interface) if isinstance(interface, str) else None
        if iface is None:
            problems.append(f"{w}.interface: unknown interface {interface!r}")

        range_value = scope.get("range")
        range_items = range_value if isinstance(range_value, list) else []
        if not isinstance(range_value, list) or len(range_items) != 2:
            problems.append(f"{w}.range: must be a 2-item list")
        range_addrs = []
        for j, value in enumerate(range_items[:2]):
            parsed = _ip(value, f"{w}.range[{j}]", problems)
            if parsed is not None:
                range_addrs.append(parsed)
        if len(range_addrs) == 2:
            if range_addrs[0].version != range_addrs[1].version:
                problems.append(f"{w}.range: start and end address families differ")
            elif int(range_addrs[0]) > int(range_addrs[1]):
                problems.append(f"{w}.range: start address must not be after end address")
            else:
                if iface is not None:
                    iface_addr = _ip(iface.get("address"), f"{w}.interface address", problems)
                    prefix = iface.get("prefix")
                    if iface_addr is not None and type(prefix) is int:
                        try:
                            iface_net = ipaddress.ip_network(
                                f"{iface_addr}/{prefix}", strict=False
                            )
                        except ValueError:
                            iface_net = None
                        if iface_net is not None:
                            if iface_addr.version != range_addrs[0].version:
                                problems.append(
                                    f"{w}.range: address family differs from interface {interface!r}"
                                )
                            elif not all(addr in iface_net for addr in range_addrs):
                                problems.append(
                                    f"{w}.range: addresses must be inside interface {interface!r} subnet"
                                )
                            else:
                                scope_ranges.append((interface, range_addrs[0], range_addrs[1], w))

        gateway = scope.get("gateway")
        gateway_addr = None
        if gateway is None and range_addrs and range_addrs[0].version == 4:
            problems.append(f"{w}.gateway: required for IPv4 scopes")
        elif gateway is not None:
            gateway_addr = _ip(gateway, f"{w}.gateway", problems)
            if gateway_addr is not None and range_addrs and gateway_addr.version != range_addrs[0].version:
                problems.append(f"{w}.gateway: address family differs from range")

        dns_servers = _list_of(scope, "dns", w, problems)
        for j, server in enumerate(dns_servers):
            _ip(server, f"{w}.dns[{j}]", problems)
        if "domain" in scope and not isinstance(scope.get("domain"), str):
            problems.append(f"{w}.domain: must be a string")
        lease = scope.get("lease")
        if lease is not None and not (
            (type(lease) is int and lease > 0)
            or (isinstance(lease, str) and DNSMASQ_LEASE_RE.match(lease))
        ):
            problems.append(f"{w}.lease: invalid dnsmasq lease value {lease!r}")

        reservations = _list_of(scope, "reservations", w, problems)
        for j, reservation in enumerate(reservations):
            rw = f"{w}.reservations[{j}]"
            if not isinstance(reservation, dict):
                problems.append(f"{rw}: must be an object")
                continue
            mac = reservation.get("mac")
            if not isinstance(mac, str) or not MAC_RE.match(mac):
                problems.append(f"{rw}.mac: invalid MAC address {mac!r}")
            address = _ip(reservation.get("address"), f"{rw}.address", problems)
            if address is not None and len(range_addrs) == 2:
                if range_addrs[0].version != range_addrs[1].version:
                    # The range-family problem above is sufficient; avoid a
                    # cross-family comparison while accumulating all errors.
                    continue
                if address.version != range_addrs[0].version:
                    problems.append(f"{rw}.address: address family differs from range")
                elif not (range_addrs[0] <= address <= range_addrs[1]):
                    # The interface subnet is the fallback for reservations
                    # outside a dynamically allocated range.
                    iface_net = None
                    if iface is not None:
                        iface_addr = _ip(iface.get("address"), f"{w}.interface address", problems)
                        prefix = iface.get("prefix")
                        if iface_addr is not None and type(prefix) is int:
                            try:
                                iface_net = ipaddress.ip_network(f"{iface_addr}/{prefix}", strict=False)
                            except ValueError:
                                pass
                    if iface_net is None or address not in iface_net:
                        problems.append(f"{rw}.address: must be inside the scope range or interface subnet")

    for i, (iface_name, start, end, where) in enumerate(scope_ranges):
        for other_iface, other_start, other_end, other_where in scope_ranges[i + 1:]:
            if iface_name == other_iface and start <= other_end and other_start <= end:
                warnings.append(
                    f"{where}.range overlaps {other_where}.range on interface {iface_name!r}"
                )

    dns = _object(doc.get("dns"), "dns", problems)
    for i, forwarder in enumerate(_list_of(dns, "forwarders", "dns", problems)):
        _ip(forwarder, f"dns.forwarders[{i}]", problems)
    if "local_domain" in dns:
        local_domain = dns.get("local_domain")
        if not isinstance(local_domain, str) or not DOMAIN_RE.match(local_domain):
            problems.append(f"dns.local_domain: invalid domain {local_domain!r}")
    for i, record in enumerate(_list_of(dns, "records", "dns", problems)):
        w = f"dns.records[{i}]"
        if not isinstance(record, dict):
            problems.append(f"{w}: must be an object")
            continue
        name = record.get("name")
        if not isinstance(name, str) or not DNS_RECORD_NAME_RE.match(name):
            problems.append(f"{w}.name: invalid bare hostname {name!r}")
        record_type = record.get("type")
        if record_type not in ("A", "AAAA", "CNAME"):
            problems.append(f"{w}.type: must be A, AAAA, or CNAME")
        value = record.get("value")
        if record_type == "A":
            _ip(value, f"{w}.value", problems, version=4)
        elif record_type == "AAAA":
            _ip(value, f"{w}.value", problems, version=6)
        elif record_type == "CNAME" and (not isinstance(value, str) or not value):
            problems.append(f"{w}.value: CNAME target must be a non-empty string")

    monitoring = _object(doc.get("monitoring"), "monitoring", problems)
    snmp = _object(monitoring.get("snmp"), "monitoring.snmp", problems)
    if snmp:
        community = snmp.get("community")
        if not isinstance(community, str) or not community or any(c in community for c in "\r\n"):
            problems.append("monitoring.snmp.community: must be a non-empty string")
        if "location" in snmp and not isinstance(snmp.get("location"), str):
            problems.append("monitoring.snmp.location: must be a string")
        for i, manager in enumerate(_list_of(snmp, "managers", "monitoring.snmp", problems)):
            w = f"monitoring.snmp.managers[{i}]"
            try:
                ipaddress.ip_address(manager)
            except (TypeError, ValueError):
                _network(manager, w, problems)
    sflow = _object(monitoring.get("sflow"), "monitoring.sflow", problems)
    if sflow:
        _ip(sflow.get("collector"), "monitoring.sflow.collector", problems)
        _port(sflow.get("port", 6343), "monitoring.sflow.port", problems)
        sampling = sflow.get("sampling", 1024)
        if type(sampling) is not int or not 1 <= sampling <= 65535:
            problems.append(f"monitoring.sflow.sampling: must be an integer from 1 to 65535, got {sampling!r}")

    for i, route in enumerate(_list_of(doc, "routes", "", problems)):
        w = f"routes[{i}]"
        if not isinstance(route, dict):
            problems.append(f"{w}: must be an object")
            continue
        dst = _network(route.get("dst"), f"{w}.dst", problems)
        via = _ip(route.get("via"), f"{w}.via", problems)
        if dst and via and dst.version != via.version:
            problems.append(f"{w}: dst and via address families differ")
        route_iface = route.get("iface")
        if not isinstance(route_iface, str) or route_iface not in iface_names:
            problems.append(f"{w}.iface: unknown interface {route_iface!r}")

    fw = _object(doc.get("firewall"), "firewall", problems)
    zones = _list_of(fw, "zones", "firewall", problems)
    zone_names = set()
    for i, zone in enumerate(zones):
        w = f"firewall.zones[{i}]"
        if not isinstance(zone, dict):
            problems.append(f"{w}: must be an object")
            continue
        name = zone.get("name")
        _name(name, w, problems)
        if isinstance(name, str):
            zone_names.add(name)
        members = zone.get("interfaces")
        if not isinstance(members, list) or not members:
            problems.append(f"{w}.interfaces: must be a non-empty list")
            continue
        for m in members:
            if not isinstance(m, str) or m not in iface_names:
                problems.append(f"{w}.interfaces: unknown interface {m!r}")
    for i, policy in enumerate(_list_of(fw, "policies", "firewall", problems)):
        w = f"firewall.policies[{i}]"
        if not isinstance(policy, dict):
            problems.append(f"{w}: must be an object")
            continue
        _name(policy.get("name"), w, problems)
        for side in ("from", "to"):
            zone = policy.get(side)
            if not isinstance(zone, str) or zone not in zone_names:
                problems.append(f"{w}.{side}: unknown zone {zone!r}")
        if policy.get("action") not in ("accept", "drop", "reject"):
            problems.append(f"{w}.action: must be accept/drop/reject")
        services = _list_of(policy, "services", w, problems)
        for s in services:
            if not isinstance(s, dict):
                problems.append(f"{w}.services: entries must be objects")
                continue
            proto = s.get("proto")
            if proto not in ("tcp", "udp", "icmp", "any"):
                problems.append(f"{w}.services: bad proto {proto!r}")
            if "port" in s:
                _port(s.get("port"), f"{w}.services.port", problems)
            if "ports" in s and proto in ("tcp", "udp"):
                for p in _list_of(s, "ports", f"{w}.services", problems):
                    _port(p, f"{w}.services.ports", problems)
            if "src" in s:
                _network(s["src"], f"{w}.services.src", problems)
            if "dst" in s:
                _network(s["dst"], f"{w}.services.dst", problems)

    for i, rule in enumerate(_list_of(fw, "nat", "firewall", problems)):
        w = f"firewall.nat[{i}]"
        if not isinstance(rule, dict):
            problems.append(f"{w}: must be an object")
            continue
        for side in ("from", "to"):
            zone = rule.get(side)
            if not isinstance(zone, str) or zone not in zone_names:
                problems.append(f"{w}.{side}: unknown zone {zone!r}")
        if rule.get("action") != "masquerade":
            problems.append(f"{w}.action: must be masquerade")

    vpn = _object(doc.get("vpn"), "vpn", problems)
    ca = _object(vpn.get("ca"), "vpn.ca", problems)
    if ca:
        _name(ca.get("name"), "vpn.ca", problems)
        for key in ("cert", "node_cert", "node_key"):
            if key in ca and not isinstance(ca[key], str):
                problems.append(f"vpn.ca.{key}: must be a string path")
    tunnel_names = set()
    for i, tunnel in enumerate(_list_of(vpn, "tunnels", "vpn", problems)):
        w = f"vpn.tunnels[{i}]"
        if not isinstance(tunnel, dict):
            problems.append(f"{w}: must be an object")
            continue
        name = tunnel.get("name")
        _name(name, w, problems)
        if isinstance(name, str):
            if name in tunnel_names:
                problems.append(f"{w}: duplicate tunnel name {name!r}")
            tunnel_names.add(name)
        if tunnel.get("type") not in ("hub", "spoke", "mesh"):
            problems.append(f"{w}.type: must be hub/spoke/mesh")
        local = _ip(tunnel.get("local"), f"{w}.local", problems)
        remote = _ip(tunnel.get("remote"), f"{w}.remote", problems)
        if local and remote and local.version != remote.version:
            problems.append(f"{w}: local and remote families differ")
        psk = tunnel.get("psk")
        # deploy writes this inside a quoted swanctl string that root loads.
        if psk is not None and (not isinstance(psk, str) or not psk.isprintable()
                                or '"' in psk or "\\" in psk):
            problems.append(f"{w}.psk: must be printable text without quotes or backslashes")
        if not tunnel.get("psk") and not (ca and ca.get("name")):
            problems.append(f"{w}: needs either a psk or a configured CA")
        subs = _list_of(tunnel, "subnets", w, problems)
        if not subs:
            problems.append(f"{w}.subnets: at least one local/remote pair is required")
        for j, pair in enumerate(subs):
            if not isinstance(pair, dict):
                problems.append(f"{w}.subnets[{j}]: must be an object")
                continue
            _network(pair.get("local"), f"{w}.subnets[{j}].local", problems)
            _network(pair.get("remote"), f"{w}.subnets[{j}].remote", problems)

    routing = _object(doc.get("routing"), "routing", problems)
    bgp = _object(routing.get("bgp"), "routing.bgp", problems)
    if bgp:
        _asn = bgp.get("asn")
        if not isinstance(_asn, int) or not 1 <= _asn <= 4294967295:
            problems.append(f"routing.bgp.asn: invalid ASN {_asn!r}")
        router_id = bgp.get("router_id")
        if router_id:
            _ip(router_id, "routing.bgp.router_id", problems)
        peers = _list_of(bgp, "peers", "routing.bgp", problems)
        seen_as = set()
        for j, peer in enumerate(peers):
            w = f"routing.bgp.peers[{j}]"
            if not isinstance(peer, dict):
                problems.append(f"{w}: must be an object")
                continue
            _ip(peer.get("address"), f"{w}.address", problems)
            _asn2 = peer.get("asn")
            if not isinstance(_asn2, int) or not 1 <= _asn2 <= 4294967295:
                problems.append(f"{w}.asn: invalid ASN {_asn2!r}")
            elif _asn2 in seen_as:
                problems.append(f"{w}: duplicate peer ASN {_asn2}")
            else:
                seen_as.add(_asn2)
            for net in _list_of(peer, "networks", w, problems):
                _network(net, f"{w}.networks", problems)

    ospf = _object(routing.get("ospf"), "routing.ospf", problems)
    if ospf:
        area_ids = set()
        for i, area in enumerate(_list_of(ospf, "areas", "routing.ospf", problems)):
            w = f"routing.ospf.areas[{i}]"
            if not isinstance(area, dict):
                problems.append(f"{w}: must be an object")
                continue
            aid = area.get("id")
            try:
                aid_addr = ipaddress.ip_address(aid)
            except (TypeError, ValueError):
                problems.append(f"{w}.id: not an IP address: {aid!r}")
                aid_addr = None
            if aid_addr is not None:
                if aid_addr.version != 4:
                    problems.append(f"{w}.id: OSPF area id must be IPv4, got IPv{aid_addr.version}")
                elif str(aid) in area_ids:
                    problems.append(f"{w}.id: duplicate area id {aid!r}")
                else:
                    area_ids.add(str(aid))
            for j, net in enumerate(_list_of(area, "networks", w, problems)):
                parsed = _network(net, f"{w}.networks[{j}]", problems)
                if parsed is not None and parsed.version != 4:
                    problems.append(f"{w}.networks[{j}]: OSPFv2 networks must be IPv4, got {net!r}")

    bfd = _object(routing.get("bfd"), "routing.bfd", problems)
    if bfd:
        for i, peer in enumerate(_list_of(bfd, "peers", "routing.bfd", problems)):
            w = f"routing.bfd.peers[{i}]"
            if not isinstance(peer, dict):
                problems.append(f"{w}: must be an object")
                continue
            _ip(peer.get("address"), f"{w}.address", problems)

    ha = _object(doc.get("ha"), "ha", problems)
    vrrp_ids: set[str] = set()
    for i, inst in enumerate(_list_of(ha, "vrrp", "ha", problems)):
        w = f"ha.vrrp[{i}]"
        if not isinstance(inst, dict):
            problems.append(f"{w}: must be an object")
            continue
        iface = inst.get("interface")
        if not isinstance(iface, str) or iface not in iface_names:
            problems.append(f"{w}.interface: unknown interface {iface!r}")
        vrid = inst.get("vrid")
        if type(vrid) is not int or not 1 <= vrid <= 255:
            problems.append(f"{w}.vrid: must be an integer 1..255, got {vrid!r}")
        else:
            key = f"{iface}:{vrid}"
            if key in vrrp_ids:
                problems.append(f"{w}: duplicate vrid {vrid} on interface {iface!r}")
            vrrp_ids.add(key)
        prio = inst.get("priority")
        if type(prio) is not int or not 1 <= prio <= 255:
            problems.append(f"{w}.priority: must be an integer 1..255, got {prio!r}")
        vip = inst.get("virtual_address")
        _ip(vip, f"{w}.virtual_address", problems)
        # The virtual address must live inside the referenced interface's subnet.
        if isinstance(vip, str) and isinstance(iface, str) and iface in iface_names:
            iface_doc = iface_names[iface]
            addr, prefix = iface_doc.get("address"), iface_doc.get("prefix")
            try:
                va = ipaddress.ip_address(vip)
            except ValueError:
                va = None
            if addr and not str(addr).startswith("0.") and va is not None:
                try:
                    net = ipaddress.ip_network(f"{addr}/{prefix}", strict=False)
                except ValueError:
                    net = None
                if net is not None and va not in net:
                    problems.append(
                        f"{w}.virtual_address: {vip!r} is outside interface "
                        f"{iface!r} subnet {net!r}")

    for i, lm in enumerate(_list_of(doc, "link_monitor", "", problems)):
        w = f"link_monitor[{i}]"
        if not isinstance(lm, dict):
            problems.append(f"{w}: must be an object")
            continue
        _name(lm.get("name"), w, problems)
        iface = lm.get("interface")
        if not isinstance(iface, str) or iface not in iface_names:
            problems.append(f"{w}.interface: unknown interface {iface!r}")
        target = lm.get("target")
        if isinstance(target, str):
            try:
                ipaddress.ip_address(target)
            except ValueError:
                pass  # allow hostnames; resolved by the linkd agent
        else:
            problems.append(f"{w}.target: must be a string, got {target!r}")
        if lm.get("proto") not in ("icmp", "tcp", "udp"):
            problems.append(f"{w}.proto: must be icmp/tcp/udp, got {lm.get('proto')!r}")
        loss = lm.get("loss_threshold")
        if loss is not None and (type(loss) is not int or not 0 <= loss <= 100):
            problems.append(f"{w}.loss_threshold: must be an integer 0..100, got {loss!r}")
        if lm.get("action") not in (None, "drop"):
            problems.append(f"{w}.action: only 'drop' is supported, got {lm.get('action')!r}")

    diagnostics = _object(doc.get("diagnostics"), "diagnostics", problems)
    capture = _object(diagnostics.get("capture"), "diagnostics.capture", problems)
    if capture:
        mf = capture.get("max_files")
        if mf is not None and (type(mf) is not int or not 1 <= mf <= 100):
            problems.append(f"diagnostics.capture.max_files: must be an integer 1..100, got {mf!r}")
        mb = capture.get("max_bytes")
        if mb is not None and (type(mb) is not int or mb < 1048576):
            problems.append(f"diagnostics.capture.max_bytes: must be an integer >= 1048576 (1 MiB), got {mb!r}")
    tftp = _object(diagnostics.get("tftp"), "diagnostics.tftp", problems)
    if tftp:
        root = tftp.get("root")
        if root is not None and (not isinstance(root, str) or not root.startswith("/")):
            problems.append(f"diagnostics.tftp.root: must be an absolute path string, got {root!r}")

    auth = _object(doc.get("auth"), "auth", problems)
    radius_cfg = _object(auth.get("radius"), "auth.radius", problems)
    if radius_cfg:
        host = radius_cfg.get("host")
        if isinstance(host, str):
            # allow IP or hostname
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if not HOSTNAME_RE.match(host):
                    problems.append(f"auth.radius.host: invalid host {host!r}")
        else:
            problems.append(f"auth.radius.host: must be a string, got {host!r}")
        _port(radius_cfg.get("port", 1812), "auth.radius.port", problems)
        secret = radius_cfg.get("secret")
        secret_file = radius_cfg.get("secret_file")
        if secret is not None and not isinstance(secret, str):
            problems.append(f"auth.radius.secret: must be a string")
        if secret_file is not None and (not isinstance(secret_file, str) or not secret_file.startswith("/")):
            problems.append(f"auth.radius.secret_file: must be an absolute path string")
        if secret is not None and secret_file is not None:
            problems.append(f"auth.radius: use either secret or secret_file, not both")
        if secret is not None:
            # Inline secret is a LAB-ONLY convenience: it stores the RADIUS
            # shared secret in cleartext inside the committed revision. The
            # production-correct form is ``secret_file`` (a 0600 file), which
            # keeps the secret out of the revisioned config.
            warnings.append(
                "auth.radius.secret is lab-only; prefer auth.radius.secret_file "
                "(0600) so the shared secret is not committed in cleartext")
        if nas_identifier := radius_cfg.get("nas_identifier"):
            if not isinstance(nas_identifier, str) or not nas_identifier:
                problems.append(f"auth.radius.nas_identifier: must be a non-empty string")
    portal = _object(auth.get("portal"), "auth.portal", problems)
    if portal:
        enabled = portal.get("enabled")
        if enabled is not None and type(enabled) is not bool:
            problems.append(f"auth.portal.enabled: must be a boolean, got {enabled!r}")
        listen = portal.get("listen")
        if listen is not None and (not isinstance(listen, str) or listen != "127.0.0.1"):
            problems.append(f"auth.portal.listen: this release only supports 127.0.0.1, got {listen!r}")
        _port(portal.get("port", 8081), "auth.portal.port", problems)
        redirect = portal.get("redirect_url")
        if redirect is not None:
            if not isinstance(redirect, str) or len(redirect) > 2048:
                problems.append("auth.portal.redirect_url: must be a URL string no longer than 2048 characters")
            else:
                try:
                    parsed = urlsplit(redirect)
                    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.fragment:
                        raise ValueError
                    if any(ord(char) < 0x20 or ord(char) == 0x7f for char in redirect):
                        raise ValueError
                except ValueError:
                    problems.append(f"auth.portal.redirect_url: invalid HTTP(S) URL {redirect!r}")
        garden = _list_of(portal, "walled_garden", "auth.portal", problems)
        for i, entry in enumerate(garden):
            w = f"auth.portal.walled_garden[{i}]"
            if not isinstance(entry, str) or not entry or len(entry) > 253:
                problems.append(f"{w}: must be a non-empty host, IP, or CIDR string")
                continue
            try:
                ipaddress.ip_network(entry, strict=False)
                continue
            except ValueError:
                pass
            if not DOMAIN_RE.match(entry) or entry.endswith("."):
                problems.append(f"{w}: must be a hostname, IP address, or CIDR")
        ttl = portal.get("session_ttl", 3600)
        if type(ttl) is not int or not 60 <= ttl <= 86400:
            problems.append(f"auth.portal.session_ttl: must be an integer from 60 to 86400, got {ttl!r}")
        session_secret_file = portal.get("session_secret_file")
        if session_secret_file is not None and (
            not isinstance(session_secret_file, str) or not session_secret_file.startswith("/")
        ):
            problems.append("auth.portal.session_secret_file: must be an absolute path string")

    logging = _object(doc.get("logging"), "logging", problems)
    for i, sink in enumerate(_list_of(logging, "syslog", "logging", problems)):
        w = f"logging.syslog[{i}]"
        if not isinstance(sink, dict):
            problems.append(f"{w}: must be an object")
            continue
        _ip(sink.get("host"), f"{w}.host", problems)
        _port(sink.get("port", 514), f"{w}.port", problems)
        if sink.get("proto", "udp") not in ("udp", "tcp", "tls"):
            problems.append(f"{w}.proto: must be udp/tcp/tls")

    if problems:
        raise SchemaError(problems)
    doc["_warnings"] = warnings
    return doc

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

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")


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

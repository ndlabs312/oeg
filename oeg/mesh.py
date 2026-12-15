"""Mesh reachability planner — the "ADVPN-shaped" routing model, computed from
configuration alone.

Model
-----
Every node is a gateway with one or more *inside* subnets (non-WAN interfaces) and
a set of IPsec tunnels declared from that node's own point of view:

    type "hub"   : this node terminates dial-in spokes; it needs a route towards
                   each spoke's inside subnet
    type "spoke" : this node dials a hub and, inside the tunnel, accepts any
                   destination (remote_ts 0.0.0.0/0); reachability is the hub's
                   decision plus the hub's advertised/summarised routes
    type "mesh"  : direct peer-to-peer shortcut tunnel to a named peer

The planner computes, per node, what must exist for the intended policy to hold:

  subnets : this node's inside networks
  routes  : static reachability entries (hub side and mesh side only)
  peers   : tunnels declared on this node, with the remote subnets they carry
  policy  : zone-level accept entries implied by reachability
  reaches : which other nodes this node can reach, and by what mechanism
            ("direct" via a mesh tunnel, or "hub" via the spoke/hub default)

It refuses to plan overlapping inside subnets and unreachable nodes rather than
producing a silently broken topology.

Addressing rules the planner enforces
--------------------------------------
* A spoke's inside subnet is reachable via the hub default (``0.0.0.0/0`` or
  ``::/0``, or an empty subnet list) *only for the same address family*: an IPv4
  default never implies reachability of an IPv6 inside network, and vice versa.
* A spoke tunnel must dial a node that actually terminates dial-in tunnels (it
  has at least one ``hub`` tunnel). A ``spoke`` tunnel pointing at an address no
  configured hub answers on is a configuration error, not "reachable anyway".
* A node that terminates spokes is a hub; a ``spoke`` tunnel declared *on* such
  a node is a hub-to-hub uplink. It becomes a route (``kind: "hub-link"``, and
  grants reach of the peer's subnets it explicitly covers) but never a default,
  so a hub cannot inherit every other node's subnet through its own uplink.

Not covered
-----------
Whether IKE/SAs come up, traffic actually survives, NAT traversal, tunnel
failure detection, or any runtime behaviour. Peer identity is matched by
transport address only (interface addresses and tunnel ``local`` addresses);
a hub reachable solely through a network object the planner cannot see must be
declared with a matching interface or tunnel ``local`` address.

This is a *planning* tool: it states intended reachability. Whether IKE/SAs come
up and traffic survives is a protocol question answered in the lab, not here.
"""
from __future__ import annotations

import ipaddress


class MeshError(ValueError):
    pass


def _net(value: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    return ipaddress.ip_network(value, strict=False)


def inside_subnets(doc: dict) -> list[str]:
    out = []
    for iface in doc.get("interfaces") or []:
        addr, prefix = iface.get("address"), iface.get("prefix")
        if not addr or str(addr).startswith("0.") or iface.get("role") == "wan":
            continue
        out.append(str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False)))
    return sorted(dict.fromkeys(out))


def _is_default(net) -> bool:
    """A default route for some address family (prefix length 0)."""
    return net.prefixlen == 0


def _is_inside_interface(doc: dict, ip) -> bool:
    """True when ``ip`` is one of the node's non-WAN interface addresses."""
    for iface in doc.get("interfaces") or []:
        if not iface.get("address") or iface.get("role") == "wan":
            continue
        try:
            if ipaddress.ip_address(str(iface["address"])) == ip:
                return True
        except ValueError:
            continue
    return False


def _hub_databases(nodes: dict[str, dict], tunnels: dict[str, list]) -> dict:
    """Map every node that terminates dial-in tunnels to the transport
    addresses the planner knows it answers on (its interface addresses and
    the ``local`` address of its own hub/mesh tunnels)."""
    dbs: dict[str, dict] = {}
    for name, declared in tunnels.items():
        if not any(t.get("type") == "hub" for t in declared):
            continue
        addrs = {}
        doc = nodes[name]
        for iface in doc.get("interfaces") or []:
            if iface.get("address"):
                try:
                    addrs[ipaddress.ip_address(str(iface["address"]))] = name
                except ValueError:
                    pass
        for t in declared:
            if t.get("local"):
                try:
                    addrs[ipaddress.ip_address(str(t["local"]))] = name
                except ValueError:
                    pass
        dbs[name] = addrs
    return dbs


def _resolve_hub(remote, dbs: dict) -> str | None:
    """The hub ``remote`` dials, if any. Unknown transport addresses are not
    guessed at: returning None means "not a configured hub"."""
    try:
        ip = ipaddress.ip_address(str(remote))
    except (ValueError, TypeError):
        return None
    hits = [name for name, addrs in dbs.items() if ip in addrs]
    return hits[0] if len(hits) == 1 else None


def plan(nodes: dict[str, dict]) -> dict:
    if not nodes:
        raise MeshError("at least one node is required")

    subnets = {name: inside_subnets(doc) for name, doc in nodes.items()}

    owner: dict[str, str] = {}
    prefixes = []
    for name, nets in subnets.items():
        for net in nets:
            prefix = _net(net)
            for other_prefix, other_name in prefixes:
                if other_name == name or not prefix.overlaps(other_prefix):
                    continue
                if prefix == other_prefix:
                    raise MeshError(f"inside subnet {net} is claimed by both {other_name!r} and {name!r}")
                raise MeshError(f"inside subnet {net} on {name!r} overlaps {other_prefix} on {other_name!r}")
            prefixes.append((prefix, name))
            owner[net] = name

    tunnels = {}
    for name, doc in nodes.items():
        declared = ((doc.get("vpn") or {}).get("tunnels")) or []
        names = [t["name"] for t in declared]
        if len(names) != len(set(names)):
            raise MeshError(f"node {name!r}: duplicate tunnel names")
        tunnels[name] = declared

    hub_dbs = _hub_databases(nodes, tunnels)

    result: dict[str, dict] = {}
    for name, doc in nodes.items():
        routes, peers, policy = [], [], []
        direct: dict[str, dict] = {}
        is_hub = any(t.get("type") == "hub" for t in tunnels[name])
        via_hub = False
        hub_default_families: set[int] = set()

        for tunnel in tunnels[name]:
            kind = tunnel.get("type")
            remote_nets = sorted({str(_net(s["remote"])) for s in tunnel.get("subnets") or []})
            if kind == "hub":
                for net in remote_nets:
                    routes.append({"dst": net, "via": tunnel["name"], "dev": tunnel["name"],
                                   "tunnel": tunnel["name"], "kind": "hub"})
            elif kind == "spoke":
                if is_hub:
                    # A hub dialling an upstream (dual-hub). The tunnel is a real
                    # uplink, so its remote TS must still become a route — that is
                    # how the hub reaches its peer — but it must NOT grant blanket
                    # reach through a default, which is what inherits every node.
                    for net in remote_nets:
                        if _is_default(_net(net)):
                            continue
                        routes.append({"dst": net, "via": tunnel.get("remote"), "dev": tunnel["name"],
                                       "tunnel": tunnel["name"], "kind": "hub-link"})
                else:
                    via_hub = True
                    if not remote_nets:
                        hub_default_families.update({4, 6})
                    if _resolve_hub(tunnel.get("remote"), hub_dbs) is None:
                        raise MeshError(
                            f"node {name!r}: tunnel {tunnel['name']!r} dials "
                            f"{tunnel.get('remote')!r}, which is no configured hub")
                    for net in remote_nets:
                        if _is_default(_net(net)):
                            hub_default_families.add(_net(net).version)
                            continue
                        routes.append({"dst": net, "via": tunnel.get("remote"), "dev": tunnel["name"],
                                       "tunnel": tunnel["name"], "kind": "spoke"})
            elif kind == "mesh":
                for net in remote_nets:
                    routes.append({"dst": net, "via": tunnel.get("remote"), "dev": tunnel["name"],
                                   "tunnel": tunnel["name"], "kind": "mesh"})
                    who = owner.get(net)
                    if who:
                        direct.setdefault(who, {"mechanism": "direct", "tunnel": tunnel["name"],
                                                "subnets": []})["subnets"].append(net)
            peers.append({"tunnel": tunnel["name"], "type": kind, "remote": tunnel.get("remote"),
                          "subnets": remote_nets})

        reaches: dict[str, dict] = {}
        for other, nets in subnets.items():
            if other == name:
                continue
            if other in direct:
                reaches[other] = direct[other]
            elif via_hub and any(_net(n).version in hub_default_families for n in nets):
                reaches[other] = {"mechanism": "hub", "tunnel": "spoke-default", "subnets": nets}
            else:
                # A hub-side route (own spoke termination, or an uplink to a peer
                # hub) towards this node's subnet counts as reachable.
                for route in routes:
                    if route["kind"] in ("hub", "hub-link") and any(_net(route["dst"]) == _net(n) for n in nets):
                        reaches[other] = {"mechanism": "hub", "tunnel": route["tunnel"], "subnets": nets}
                        break
        for other, info in reaches.items():
            policy.append({"from": "lan", "to": "vpn", "peer": other, "action": "accept",
                           "subnets": sorted(info["subnets"]), "mechanism": info["mechanism"]})

        result[name] = {"hostname": doc.get("system", {}).get("hostname"), "subnets": subnets[name],
                        "routes": routes, "peers": sorted(peers, key=lambda p: p["tunnel"]),
                        "policy": policy, "reaches": sorted(reaches),
                        "reach_detail": {k: reaches[k] for k in sorted(reaches)}}

    for name, entry in result.items():
        missing = {other for other in nodes if other != name and other not in entry["reaches"]}
        if missing:
            raise MeshError(f"node {name!r} has no route to {sorted(missing)}")

    return result

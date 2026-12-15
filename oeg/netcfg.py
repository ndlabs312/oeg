"""Interface / addressing / routing command planner.

Produces the argv lists that bring the kernel networking into the state described
by an oeg document. No shell strings, no execution: callers run the argv lists.

Not covered here: WAN DHCP clients (flagged, handled by the platform layer),
link-local addressing, VLAN stacking beyond device naming, kernel module loading.
"""
from __future__ import annotations

import ipaddress


class NetcfgError(ValueError):
    pass


def _device(doc: dict, interface_name: str) -> str:
    for iface in doc.get("interfaces") or []:
        if iface["name"] == interface_name:
            return iface["device"]
    raise NetcfgError(f"unknown interface {interface_name!r}")


def dhcp_wan(doc: dict) -> list[dict]:
    """WAN interfaces that rely on DHCP; the platform layer satisfies these."""
    return [{"interface": i["name"], "device": i["device"]}
            for i in (doc.get("interfaces") or [])
            if i.get("role") == "wan" and (not i.get("address") or str(i["address"]).startswith("0."))]


def ip_commands(doc: dict) -> list[list[str]]:
    """Ordered argv lists: link up -> addresses -> routes.

    Deterministic: identical documents produce byte-identical lists. Addresses use
    `ip addr replace` so re-application is idempotent.
    """
    interfaces = doc.get("interfaces") or []
    if not interfaces:
        raise NetcfgError("no interfaces configured")
    seen = set()
    for iface in interfaces:
        if iface["name"] in seen:
            raise NetcfgError(f"duplicate interface {iface['name']!r}")
        seen.add(iface["name"])

    cmds: list[list[str]] = [["ip", "link", "set", "dev", i["device"], "up"] for i in interfaces]

    for iface in interfaces:
        addr = iface.get("address")
        if not addr or str(addr).startswith("0."):
            continue
        net = f"{addr}/{iface['prefix']}"
        ipaddress.ip_interface(net)
        cmds.append(["ip", "addr", "replace", net, "dev", iface["device"]])

    for route in doc.get("routes") or []:
        cmd = ["ip", "route", "replace", route["dst"], "via", route["via"],
               "dev", _device(doc, route["iface"])]
        if route.get("metric") is not None:
            cmd += ["metric", str(route["metric"])]
        cmds.append(cmd)

    return cmds

"""Tests for the network-core planner. Run: python3 -m unittest -v"""
import json
import unittest
from pathlib import Path

from oeg import netcfg, render, schema

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "hub.json"


def example() -> dict:
    return json.loads(EXAMPLE.read_text())


class NetcfgTests(unittest.TestCase):
    def test_link_up_first_then_addresses_then_routes(self):
        cmds = netcfg.ip_commands(example())
        kinds = [c[1] if c[1] != "addr" else "addr" for c in cmds]
        first_route = next(i for i, c in enumerate(cmds) if c[1] == "route")
        last_addr = max(i for i, c in enumerate(cmds) if c[1] == "addr")
        last_link = max(i for i, c in enumerate(cmds) if c[1] == "link")
        self.assertLess(last_link, min(i for i, c in enumerate(cmds) if c[1] == "addr"))
        self.assertLess(last_addr, first_route)

    def test_commands_are_argv_lists_not_strings(self):
        for cmd in netcfg.ip_commands(example()):
            self.assertIsInstance(cmd, list)
            self.assertTrue(all(isinstance(part, str) for part in cmd))
            self.assertEqual(cmd[0], "ip")

    def test_deterministic(self):
        self.assertEqual(netcfg.ip_commands(example()), netcfg.ip_commands(example()))

    def test_routes_use_device_not_logical_name(self):
        cmds = netcfg.ip_commands(example())
        route = next(c for c in cmds if c[1] == "route")
        self.assertIn("eth0", route)
        self.assertNotIn("wan1", route)

    def test_metric_emitted_when_present(self):
        doc = example()
        doc["routes"] = [{"dst": "10.9.0.0/16", "via": "10.123.50.1", "iface": "wan1", "metric": 50}]
        route = next(c for c in netcfg.ip_commands(doc) if c[1] == "route")
        self.assertEqual(route[-2:], ["metric", "50"])

    def test_ipv6(self):
        doc = example()
        doc["interfaces"].append({"name": "v6lan", "device": "eth3",
                                  "address": "2001:db8:10::1", "prefix": 64, "role": "lan"})
        doc["routes"].append({"dst": "2001:db8:20::/64", "via": "2001:db8:10::2", "iface": "v6lan"})
        cmds = netcfg.ip_commands(doc)
        self.assertIn(["ip", "addr", "replace", "2001:db8:10::1/64", "dev", "eth3"], cmds)

    def test_unknown_route_iface(self):
        doc = example()
        doc["routes"][0]["iface"] = "ghost"
        with self.assertRaises(netcfg.NetcfgError):
            netcfg.ip_commands(doc)

    def test_dhcp_wan_flagged_not_addressed(self):
        doc = example()
        doc["interfaces"][0] = {"name": "wan1", "device": "eth0", "address": "0.0.0.0",
                                "prefix": 0, "role": "wan", "wan": True}
        self.assertEqual(netcfg.dhcp_wan(doc), [{"interface": "wan1", "device": "eth0"}])
        self.assertFalse(any(c[1] == "addr" and "eth0" in c for c in netcfg.ip_commands(doc)))


class RenderAddressTests(unittest.TestCase):
    def test_tunnel_local_must_be_an_interface_address(self):
        doc = example()
        doc["vpn"]["tunnels"][0]["local"] = "10.99.99.99"
        with self.assertRaises(render.RenderError):
            render.strongswan(doc)

    def test_tunnel_local_uses_interface_prefix(self):
        text = render.strongswan(example())
        self.assertIn("local_addrs = 10.123.50.10/24", text)
        self.assertNotIn("10.123.50.10/32", text.split("connections")[1].split("}")[0])


if __name__ == "__main__":
    unittest.main()

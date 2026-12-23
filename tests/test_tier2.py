"""Tests for Tier 2 features: OSPF/BFD routing, VRRP/HA, link monitoring, and
certificate-based IPsec. No system state is touched; everything is render /
schema / pure-logic level, matching the existing test conventions.

Run: python3 -m unittest tests.test_tier2
"""
import json
import unittest
from pathlib import Path

from oeg import deploy, render, schema
from oeg import linkd as linkd_mod

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
HUB = json.loads((EXAMPLES / "hub.json").read_text())


def _hub(**overrides):
    import copy
    doc = copy.deepcopy(HUB)
    for path, value in overrides.items():
        node = doc
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return doc


class OspfBfdTests(unittest.TestCase):
    def test_frr_renders_ospf_and_bfd(self):
        doc = _hub()
        doc["routing"]["ospf"] = {"areas": [{"id": "0.0.0.0", "networks": ["172.27.1.0/24"]}]}
        doc["routing"]["bfd"] = {"peers": [{"address": "10.123.50.20"}]}
        text = render.frr(schema.validate(doc))
        self.assertIn("router ospf", text)
        self.assertIn("network 172.27.1.0/24 area 0.0.0.0", text)
        self.assertIn("bfd", text)
        self.assertIn("peer 10.123.50.20", text)
        # BGP still rendered alongside.
        self.assertIn("router bgp 65010", text)

    def test_frr_none_without_any_protocol(self):
        doc = _hub()
        doc["routing"] = {}
        self.assertIsNone(render.frr(schema.validate(doc)))

    def test_ospf_only_renders_no_bgp(self):
        doc = _hub()
        doc["routing"] = {"ospf": {"areas": [{"id": "0.0.0.0", "networks": ["172.27.1.0/24"]}]}}
        text = render.frr(schema.validate(doc))
        self.assertIn("router ospf", text)
        self.assertNotIn("router bgp", text)

    def test_ospf_network_must_be_ipv4(self):
        doc = _hub()
        doc["routing"]["ospf"] = {"areas": [{"id": "0.0.0.0", "networks": ["2001:db8::/32"]}]}
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("IPv4" in p for p in ctx.exception.problems))

    def test_ospf_area_id_must_be_ipv4(self):
        doc = _hub()
        doc["routing"]["ospf"] = {"areas": [{"id": "2001:db8::1", "networks": ["172.27.1.0/24"]}]}
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("area id" in p for p in ctx.exception.problems))


class VrrpHaTests(unittest.TestCase):
    def test_keepalived_none_without_ha(self):
        doc = _hub()
        self.assertIsNone(render.keepalived(doc))

    def test_keepalived_renders_instance(self):
        doc = _hub()
        doc["ha"] = {"vrrp": [{"interface": "lan1", "vrid": 10,
                              "priority": 100, "virtual_address": "172.27.1.1"}]}
        text = render.keepalived(schema.validate(doc))
        self.assertIn("vrrp_instance lan1", text)
        self.assertIn("interface eth1", text)
        self.assertIn("virtual_router_id 10", text)
        self.assertIn("priority 100", text)
        self.assertIn("172.27.1.1", text)

    def test_virtual_address_must_be_inside_iface_subnet(self):
        doc = _hub()
        doc["ha"] = {"vrrp": [{"interface": "lan1", "vrid": 10,
                              "priority": 100, "virtual_address": "10.9.9.9"}]}
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("outside interface" in p for p in ctx.exception.problems))

    def test_vrid_out_of_range_rejected(self):
        doc = _hub()
        doc["ha"] = {"vrrp": [{"interface": "lan1", "vrid": 0,
                              "priority": 100, "virtual_address": "172.27.1.1"}]}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)


class CertIpsecTests(unittest.TestCase):
    def test_psk_auth_by_default(self):
        text = render.strongswan(HUB)
        self.assertIn("auth = psk", text)
        self.assertNotIn("auth = pubkey", text)

    def test_pubkey_auth_when_ca_has_material(self):
        doc = _hub()
        doc["vpn"]["ca"] = {"name": "oeg-lab",
                            "cert": "/etc/oeg/pki/ca.crt",
                            "node_cert": "/etc/oeg/pki/node.crt",
                            "node_key": "/etc/oeg/pki/node.key"}
        text = render.strongswan(schema.validate(doc))
        self.assertIn("auth = pubkey", text)
        self.assertIn("certs = node.crt", text)
        self.assertNotIn("auth = psk", text)

    def test_ca_with_only_name_falls_back_to_psk(self):
        doc = _hub()
        doc["vpn"]["ca"] = {"name": "oeg-lab"}
        text = render.strongswan(schema.validate(doc))
        self.assertIn("auth = psk", text)
        self.assertNotIn("auth = pubkey", text)

    def test_ca_paths_must_be_strings(self):
        doc = _hub()
        doc["vpn"]["ca"] = {"name": "oeg-lab", "cert": 123}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)


class LinkdTests(unittest.TestCase):
    def _monitors(self):
        doc = _hub()
        doc["link_monitor"] = [
            {"name": "wan-uptime", "interface": "wan1", "target": "8.8.8.8",
             "proto": "icmp", "loss_threshold": 10, "action": "drop"},
        ]
        return linkd_mod.load_monitors(schema.validate(doc))

    def test_load_monitors_maps_device(self):
        mons = self._monitors()
        self.assertEqual(len(mons), 1)
        self.assertEqual(mons[0].device, "eth0")  # wan1 -> eth0 in hub.json
        self.assertEqual(mons[0].name, "wan-uptime")

    def test_evaluate_flips_degraded_on_loss(self):
        mons = self._monitors()
        decisions = linkd_mod.evaluate(mons, {"wan-uptime": False})
        self.assertEqual(len(decisions), 1)
        self.assertTrue(decisions[0].degraded)

    def test_evaluate_recovers_when_healthy(self):
        mons = self._monitors()
        linkd_mod.evaluate(mons, {"wan-uptime": False})
        decisions = linkd_mod.evaluate(mons, {"wan-uptime": True})
        self.assertEqual(len(decisions), 1)
        self.assertFalse(decisions[0].degraded)

    def test_render_state_is_json(self):
        mons = self._monitors()
        state = json.loads(linkd_mod.render_state(mons))
        self.assertEqual(state["links"][0]["name"], "wan-uptime")
        self.assertFalse(state["links"][0]["degraded"])

    def test_interval_parsing(self):
        self.assertEqual(linkd_mod._interval_seconds("5s"), 5.0)
        self.assertEqual(linkd_mod._interval_seconds("500ms"), 0.5)
        self.assertEqual(linkd_mod._interval_seconds("1m"), 60.0)


class Tier2ExampleTests(unittest.TestCase):
    def test_tier2_ha_example_complete(self):
        doc = json.loads((EXAMPLES / "tier2_ha.json").read_text())
        schema.validate(doc)
        # every Tier 2 renderer produces non-empty output for the example
        self.assertIn("router ospf", render.frr(doc))
        self.assertIn("bfd", render.frr(doc))
        self.assertIn("vrrp_instance lan1", render.keepalived(doc))
        self.assertIn("vrrp_instance wan1", render.keepalived(doc))
        self.assertIn("auth = pubkey", render.strongswan(doc))
        mons = linkd_mod.load_monitors(doc)
        self.assertEqual(mons[0].name, "wan-uptime")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for oeg schema, store and renderers. Run: python3 -m unittest -v"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oeg import configd, render, schema
from oeg.store import Store, StoreError

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "hub.json"


def load_example() -> dict:
    return json.loads(EXAMPLE.read_text())


class SchemaTests(unittest.TestCase):
    def test_example_is_valid(self):
        schema.validate(load_example())

    def test_bad_hostname(self):
        doc = load_example()
        doc["system"]["hostname"] = "-nope-"
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("hostname" in p for p in ctx.exception.problems))

    def test_unknown_zone_rejected(self):
        doc = load_example()
        doc["firewall"]["policies"][0]["from"] = "ghost"
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("unknown zone" in p for p in ctx.exception.problems))

    def test_policy_and_route_errors_reported_together(self):
        doc = load_example()
        doc["routes"][0]["via"] = "not-an-ip"
        doc["firewall"]["policies"][0]["action"] = "allow"
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertEqual(len(ctx.exception.problems), 2)

    def test_bad_port(self):
        doc = load_example()
        doc["firewall"]["policies"][0]["services"] = [{"proto": "tcp", "port": 70000}]
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)

    def test_spoke_requires_psk_or_ca(self):
        doc = load_example()
        for t in doc["vpn"]["tunnels"]:
            t.pop("psk", None)
        doc["vpn"].pop("ca", None)
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)

    def test_family_mismatch(self):
        doc = load_example()
        doc["vpn"]["tunnels"][0]["remote"] = "2001:db8::1"
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("families differ" in p for p in ctx.exception.problems))

    def test_malformed_sections_and_references_report_schema_errors(self):
        doc = load_example()
        doc["system"] = "invalid"
        doc["routes"][0]["iface"] = []
        doc["routing"]["bgp"]["peers"] = 1
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertIn("system: must be an object", ctx.exception.problems)
        self.assertIn("routes[0].iface: unknown interface []", ctx.exception.problems)
        self.assertIn("routing.bgp.peers: must be a list", ctx.exception.problems)

    def test_dhcp_scope_is_validated_against_interface_subnet(self):
        doc = load_example()
        schema.validate(doc)

        doc["dhcp"]["scopes"][0]["range"] = ["10.0.0.10", "10.0.0.20"]
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("inside interface" in p for p in ctx.exception.problems))

        doc = load_example()
        doc["dhcp"]["scopes"][0]["range"] = ["172.27.1.100", "2001:db8::20"]
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("families differ" in p for p in ctx.exception.problems))

        doc = load_example()
        doc["dhcp"]["scopes"][0]["reservations"][0]["mac"] = "not-a-mac"
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("invalid MAC" in p for p in ctx.exception.problems))


class RenderTests(unittest.TestCase):
    def test_nft_syntax_shape(self):
        text = render.nftables(load_example())
        self.assertIn("table inet oeg", text)
        self.assertIn("chain input", text)
        self.assertIn("type filter hook input priority filter; policy drop;", text)
        self.assertIn('iifname @zone_lan counter tcp dport 22 accept', text)
        self.assertIn("chain output", text)
        self.assertIn("policy drop", text)
        self.assertIn("ct state established,related counter accept", text)
        self.assertIn('set zone_vpn { type ifname; elements = { "eth2" } }', text)
        self.assertIn("tcp dport { 80, 443 }", text)
        self.assertEqual(text.count("{"), text.count("}"))

    def test_nft_drop_policy_has_no_service_match(self):
        doc = load_example()
        doc["firewall"]["policies"] = [{"name": "deny-all", "from": "wan", "to": "lan", "action": "drop"}]
        text = render.nftables(doc)
        self.assertIn("oifname @zone_lan counter drop", text)

    def test_tier1_renderers(self):
        doc = load_example()
        dnsmasq = render.dnsmasq(doc)
        self.assertIn("dhcp-range=tag:lan1,172.27.1.100,172.27.1.200,12h", dnsmasq)
        self.assertIn("interface=eth1", dnsmasq)
        self.assertIn("dhcp-host=52:54:00:ab:cd:ef,172.27.1.10", dnsmasq)
        self.assertIn("server=1.1.1.1", dnsmasq)
        self.assertIn("address=/printer.lab/172.27.1.50", dnsmasq)
        self.assertIn("cname=mail.lab,oeg.lab", dnsmasq)
        self.assertIn("rocommunity public 172.27.1.17", render.snmp(doc))
        self.assertIn("syslocation rack-1", render.snmp(doc))
        self.assertIn("udpport = 6343", render.sflow(doc))
        self.assertIn("sampling = 1024", render.sflow(doc))
        self.assertIn("server 1.1.1.1 iburst", render.chrony(doc))
        self.assertIn("driftfile /var/lib/chrony/drift", render.chrony(doc))

        bare = load_example()
        for key in ("dhcp", "dns", "monitoring"):
            bare.pop(key, None)
        bare["system"].pop("ntp", None)
        self.assertIsNone(render.dnsmasq(bare))
        self.assertIsNone(render.snmp(bare))
        self.assertIsNone(render.sflow(bare))
        self.assertIsNone(render.chrony(bare))

    def test_nft_nat_masquerades_between_declared_zones(self):
        doc = load_example()
        doc["firewall"]["nat"] = [{"from": "lan", "to": "wan", "action": "masquerade"}]
        text = render.nftables(schema.validate(doc))
        self.assertIn("table ip oeg_nat", text)
        self.assertIn('iifname { "eth1" } oifname { "eth0" } masquerade', text)

    def test_nft_ipv6_service_uses_ipv6_address_match(self):
        doc = load_example()
        doc["firewall"]["policies"][0]["services"] = [
            {"proto": "tcp", "port": 443, "src": "2001:db8::23/64", "dst": "2001:db8:1::/64"}
        ]
        text = render.nftables(schema.validate(doc))
        self.assertIn("ip6 saddr 2001:db8::/64 ip6 daddr 2001:db8:1::/64 accept", text)

    def test_frr_child_only_when_bgp(self):
        doc = load_example()
        text = render.frr(doc)
        self.assertIn("router bgp 65010", text)
        self.assertIn("neighbor 10.123.50.2 remote-as 65020", text)
        self.assertIn("network 172.27.1.0/24", text)
        self.assertIn("ip prefix-list PFX-65020 permit 172.27.2.0/24 le 32", text)
        doc["routing"] = {"bgp": None}
        self.assertIsNone(render.frr(doc))

    def test_swan_spoke_requests_any(self):
        doc = load_example()
        doc["vpn"]["tunnels"][0]["type"] = "spoke"
        doc["vpn"]["tunnels"][0]["remote"] = "10.123.50.1"
        text = render.strongswan(doc)
        self.assertIn("local_addrs = 10.123.50.10\n", text)
        self.assertIn("remote_addrs = 10.123.50.1\n", text)
        self.assertIn("local_ts = 172.27.1.0/24\n", text)
        self.assertIn("remote_ts = 0.0.0.0/0", text)
        self.assertIn("version = 2", text)

    def test_swan_ipv6_spoke_selectors(self):
        doc = load_example()
        doc["interfaces"][0].update(address="2001:0db8:1:0:0:0:0:1", prefix=64)
        doc["vpn"]["tunnels"] = [{
            "name": "v6-spoke", "type": "spoke", "local": "2001:db8:1::1",
            "remote": "2001:db8:1::2", "psk": "fixture",
            "subnets": [{"local": "2001:db8:2::/64", "remote": "2001:db8:3::/64"}],
        }]
        text = render.strongswan(schema.validate(doc))
        self.assertIn("local_addrs = 2001:db8:1::1\n", text)
        self.assertIn("remote_addrs = 2001:db8:1::2\n", text)
        self.assertIn("local_ts = 2001:db8:2::/64\n", text)
        self.assertIn("remote_ts = ::/0\n", text)

    def test_swan_hub_has_no_remote_addrs(self):
        text = render.strongswan(load_example())
        self.assertNotIn("remote_addrs", text)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.applied = []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, apply=None):
        def default(doc, rev):
            self.applied.append((rev, doc["system"]["hostname"]))
        return Store(self.root, apply=apply or default, clock=lambda: 1000.0)

    def test_rejected_render_keeps_previous_artifacts(self):
        doc = load_example()
        configd.apply_config(doc, 1, self.root, check=False)
        out = self.root / "rendered"
        before = {path.name: path.read_text() for path in out.iterdir()}
        doc["firewall"]["policies"] = []
        doc["routing"]["bgp"] = None

        with patch.object(configd, "_check_rendered", side_effect=RuntimeError("invalid")):
            with self.assertRaisesRegex(RuntimeError, "invalid"):
                configd.apply_config(doc, 2, self.root)

        self.assertEqual({p.name: p.read_text() for p in out.iterdir()}, before)

    def test_default_rollback_uses_previous_successful_revision(self):
        def apply(doc, rev):
            if rev == 2 or rev == 4:
                raise RuntimeError("rejected")

        store = self.make(apply=apply)
        doc = load_example()
        for rev in (1, 2, 3, 4):
            store.set_candidate(doc)
            if rev in (2, 4):
                with self.assertRaises(StoreError):
                    store.commit()
            else:
                self.assertEqual(store.commit(), rev)

        self.assertEqual(store.current(), 3)
        self.assertEqual(store.rollback(), 1)
        self.assertEqual(store.current(), 1)

    def test_direct_commit_failure_preserves_pending_candidate(self):
        def apply(doc, rev):
            self.assertEqual(doc["system"]["hostname"], "seed")
            # The file omits schema.validate's _warnings annotation; the
            # in-memory object the callback receives still has it.
            self.assertNotIn("_warnings", store.candidate())
            self.assertEqual(store.candidate(), {k: v for k, v in pending.items() if k != "_warnings"})
            raise RuntimeError("rejected")

        store = self.make(apply=apply)
        pending = load_example()
        store.set_candidate(pending)
        seed = load_example()
        seed["system"]["hostname"] = "seed"

        with self.assertRaisesRegex(StoreError, "rejected"):
            store.commit_document(seed)

        self.assertNotIn("_warnings", store.candidate())
        self.assertEqual(store.candidate(), {k: v for k, v in pending.items() if k != "_warnings"})
        self.assertIsNone(store.current())

    def test_commit_creates_revision_and_sets_current(self):
        store = self.make()
        store.set_candidate(load_example())
        rev = store.commit(note="initial")
        self.assertEqual(rev, 1)
        self.assertEqual(store.current(), 1)
        self.assertEqual(self.applied, [(1, "oeg-hub")])
        self.assertFalse(store.candidate_path.exists())
        journal = store.journal()
        self.assertEqual(journal[-1]["event"], "committed")
        self.assertEqual(journal[-1]["note"], "initial")

    def test_second_commit_increments(self):
        store = self.make()
        doc = load_example()
        store.set_candidate(doc)
        store.commit()
        doc["system"]["hostname"] = "oeg-hub-2"
        store.set_candidate(doc)
        self.assertEqual(store.commit(), 2)
        self.assertEqual(store.load(2)["system"]["hostname"], "oeg-hub-2")

    def test_bad_candidate_never_written(self):
        store = self.make()
        doc = load_example()
        doc["system"]["hostname"] = "in valid"
        with self.assertRaises(schema.SchemaError):
            store.set_candidate(doc)
        self.assertFalse(store.candidate_path.exists())

    def test_apply_failure_rolls_back_pointer(self):
        store = self.make()
        store.set_candidate(load_example())
        store.commit()

        def boom(doc, rev):
            raise RuntimeError("systemd reload failed")
        store.apply = boom
        doc = load_example()
        doc["system"]["hostname"] = "broken"
        store.set_candidate(doc)
        with self.assertRaises(StoreError):
            store.commit()
        self.assertEqual(store.current(), 1)                # still on the good rev
        self.assertEqual(store.load(1)["system"]["hostname"], "oeg-hub")
        self.assertEqual(store.journal()[-1]["event"], "commit-rejected")
        self.assertIn("systemd reload failed", store.journal()[-1]["detail"])

    def test_rollback_to_previous(self):
        store = self.make()
        a = load_example()
        store.set_candidate(a)
        store.commit()
        b = load_example()
        b["system"]["hostname"] = "v2"
        store.set_candidate(b)
        store.commit()
        self.assertEqual(store.rollback(), 1)
        self.assertEqual(store.load()["system"]["hostname"], "oeg-hub")
        self.assertEqual(store.journal()[-1]["event"], "rollback")

    def test_commit_without_candidate(self):
        store = self.make()
        with self.assertRaises(StoreError):
            store.commit()

    def test_discard(self):
        store = self.make()
        store.set_candidate(load_example())
        store.discard()
        self.assertIsNone(store.candidate())


if __name__ == "__main__":
    unittest.main()

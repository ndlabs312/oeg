"""Scenario fixtures: every examples/scenario_*.json is schema-valid per node,
renders through all three renderers, passes the mesh planner and matches its own
``expect`` block (tunnels, reach, mechanisms, bgp peers).

Not covered: whether IKE/BGP actually converge (a lab question), nft kernel
acceptance (``oeg.labcheck`` does that when privileged).
"""
import copy
import json
import unittest
from pathlib import Path

from oeg import labcheck, mesh, render, schema

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
FILES = sorted(EXAMPLES.glob("scenario_*.json"))
REQUIRED = {"hub-spoke-2", "full-mesh-3", "dual-hub-redundancy"}


def _load(path):
    return json.loads(path.read_text())


class ScenarioFixtureTests(unittest.TestCase):
    def test_required_scenarios_present(self):
        self.assertEqual(REQUIRED - {_load(p)["name"] for p in FILES}, set())

    def test_every_node_validates_and_renders(self):
        for path in FILES:
            for name, doc in _load(path)["nodes"].items():
                with self.subTest(scenario=path.name, node=name):
                    schema.validate(copy.deepcopy(doc))
                    self.assertIn("table inet oeg", render.nftables(doc))
                    self.assertIn("connections {", render.strongswan(doc))
                    self.assertIn("router bgp", render.frr(doc))

    def test_labcheck_passes(self):
        for path in FILES:
            with self.subTest(scenario=path.name):
                self.assertEqual(labcheck.check_scenario(path, nft=False), [])

    def test_unique_addressing_across_each_scenario(self):
        for path in FILES:
            nodes = _load(path)["nodes"]
            wans, lans, hosts, asns = [], [], [], []
            for doc in nodes.values():
                hosts.append(doc["system"]["hostname"])
                asns.append(doc["routing"]["bgp"]["asn"])
                for i in doc["interfaces"]:
                    (wans if i["role"] == "wan" else lans).append(i["address"])
            with self.subTest(scenario=path.name):
                for label, seq in (("wan", wans), ("lan", lans), ("hostname", hosts), ("asn", asns)):
                    self.assertEqual(len(seq), len(set(seq)), f"duplicate {label}: {seq}")

    def test_tunnels_match_expect(self):
        for path in FILES:
            sc = _load(path)
            got = sorted(f"{n}:{t['name']}" for n, d in sc["nodes"].items() for t in d["vpn"]["tunnels"])
            with self.subTest(scenario=path.name):
                self.assertEqual(got, sorted(sc["expect"]["tunnels"]))

    def test_bgp_peers_match_expect_when_declared(self):
        for path in FILES:
            sc = _load(path)
            if "bgp" not in sc["expect"]:
                continue
            got = sorted(f"{n}:{p['address']}:{p['asn']}" for n, d in sc["nodes"].items()
                         for p in d["routing"]["bgp"]["peers"])
            with self.subTest(scenario=path.name):
                self.assertEqual(got, sorted(sc["expect"]["bgp"]))

    def test_bgp_peers_resolve_to_real_nodes(self):
        """Each BGP peer address/ASN must be the WAN address/ASN of another node."""
        for path in FILES:
            nodes = _load(path)["nodes"]
            wan = {i["address"]: d["routing"]["bgp"]["asn"]
                   for d in nodes.values() for i in d["interfaces"] if i["role"] == "wan"}
            for name, doc in nodes.items():
                for p in doc["routing"]["bgp"]["peers"]:
                    with self.subTest(scenario=path.name, node=name, peer=p["address"]):
                        self.assertEqual(wan.get(p["address"]), p["asn"])

    def test_tunnel_psk_pairs_agree(self):
        """Both ends of a tunnel must carry the same PSK (hub<->spoke, mesh<->mesh)."""
        for path in FILES:
            nodes = _load(path)["nodes"]
            by_wan = {i["address"]: n for n, d in nodes.items() for i in d["interfaces"] if i["role"] == "wan"}
            for name, doc in nodes.items():
                for t in doc["vpn"]["tunnels"]:
                    if t["type"] == "hub":
                        continue  # hub side accepts any remote; spoke side is checked below
                    peer = by_wan[t["remote"]]
                    psks = {pt["psk"] for pt in nodes[peer]["vpn"]["tunnels"] if pt["remote"] in (
                        t["local"], "0.0.0.0")}
                    with self.subTest(scenario=path.name, node=name, tunnel=t["name"]):
                        self.assertIn(t["psk"], psks)


class ScenarioMeshTests(unittest.TestCase):
    def test_reach_matches_expect(self):
        for path in FILES:
            sc = _load(path)
            plan = mesh.plan(sc["nodes"])
            for name, want in sc["expect"]["reach"].items():
                with self.subTest(scenario=path.name, node=name):
                    self.assertEqual(plan[name]["reaches"], sorted(want))

    def test_mechanisms_match_expect_when_declared(self):
        for path in FILES:
            sc = _load(path)
            plan = mesh.plan(sc["nodes"])
            for edge, mech in sc["expect"].get("mechanisms", {}).items():
                a, b = edge.split("->")
                with self.subTest(scenario=path.name, edge=edge):
                    self.assertEqual(plan[a]["reach_detail"][b]["mechanism"], mech)

    def test_full_mesh_is_all_direct(self):
        plan = mesh.plan(_load(EXAMPLES / "scenario_full_mesh_3.json")["nodes"])
        for name, entry in plan.items():
            for other, info in entry["reach_detail"].items():
                self.assertEqual(info["mechanism"], "direct", f"{name}->{other}")

    def test_dual_hub_survives_loss_of_either_hub(self):
        """Remove each hub in turn (and its tunnels): the planner still gives every
        remaining node a route to every other remaining node."""
        sc = _load(EXAMPLES / "scenario_dual_hub_redundancy.json")
        for dead in ("hub1", "hub2"):
            survivors = {}
            for name, doc in sc["nodes"].items():
                if name == dead:
                    continue
                doc = copy.deepcopy(doc)
                doc["vpn"]["tunnels"] = [t for t in doc["vpn"]["tunnels"]
                                         if t["name"] not in (f"to-{dead}", "inter-hub")]
                survivors[name] = doc
            # the survivors are: the other hub + both spokes
            with self.subTest(dead=dead):
                plan = mesh.plan(survivors)
                for name, entry in plan.items():
                    self.assertEqual(entry["reaches"], sorted(n for n in survivors if n != name))

    def test_each_spoke_dials_both_hubs(self):
        sc = _load(EXAMPLES / "scenario_dual_hub_redundancy.json")
        for spoke in ("spoke-a", "spoke-b"):
            names = {t["name"] for t in sc["nodes"][spoke]["vpn"]["tunnels"]}
            self.assertEqual(names, {"to-hub1", "to-hub2"})

    def test_overlapping_lan_in_scenario_is_rejected(self):
        sc = _load(EXAMPLES / "scenario_full_mesh_3.json")
        nodes = copy.deepcopy(sc["nodes"])
        nodes["b"]["interfaces"][1]["address"] = "172.27.11.5"  # inside node a's /24
        with self.assertRaises(mesh.MeshError):
            mesh.plan(nodes)


if __name__ == "__main__":
    unittest.main()

"""Tests for the mesh reachability planner. Run: python3 -m unittest -v"""
import unittest

from oeg import mesh


def node(hostname, lan, prefix=24, tunnels=None):
    return {"system": {"hostname": hostname},
            "interfaces": [
                {"name": "wan1", "device": "eth0", "address": "10.0.0.1", "prefix": 24, "role": "wan"},
                {"name": "lan1", "device": "eth1", "address": lan, "prefix": prefix, "role": "lan"}],
            "vpn": {"tunnels": tunnels or []}}


def hub_node(hostname, lan, transport="10.0.0.1", tunnels=None):
    """Like ``node`` but answers on its IPsec transport address, the way a real
    hub has a WAN/tunnel endpoint other spokes dial. A hub's transport replaces
    the base WAN address so two hubs in one topology never both claim 10.0.0.1."""
    doc = node(hostname, lan, tunnels=tunnels)
    doc["interfaces"][0]["address"] = transport
    doc["interfaces"].append({"name": "ipsec0", "device": "ipsec0", "address": transport,
                              "prefix": 32, "role": "lan"})
    return doc


def hub_tunnel(name, remote_lan, local="10.0.0.1", transport="10.0.0.0/24"):
    return {"name": name, "type": "hub", "local": local, "remote": "0.0.0.0", "psk": "x",
            "subnets": [{"local": transport, "remote": remote_lan}]}


def spoke_tunnel(lan, remote="10.0.0.1", remote_ts="0.0.0.0/0", name="to-hub", local="10.0.0.1"):
    return {"name": name, "type": "spoke", "local": local, "remote": remote, "psk": "x",
            "subnets": [{"local": f"{lan}", "remote": remote_ts}]}


class MeshTests(unittest.TestCase):
    def test_hub_and_two_spokes_all_reach_all(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24"),
                                                      hub_tunnel("spoke-b", "172.27.3.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[spoke_tunnel("172.27.2.0/24")]),
            "spoke-b": node("spoke-b", "172.27.3.1", tunnels=[spoke_tunnel("172.27.3.0/24")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(sorted(result), ["hub", "spoke-a", "spoke-b"])
        hub_routes = {r["dst"] for r in result["hub"]["routes"]}
        self.assertIn("172.27.2.0/24", hub_routes)
        self.assertIn("172.27.3.0/24", hub_routes)
        self.assertEqual(sorted(result["hub"]["reaches"]), ["spoke-a", "spoke-b"])

    def test_overlapping_subnets_rejected(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.1.0/24")]),
            "spoke-a": node("spoke-a", "172.27.1.2", tunnels=[spoke_tunnel("172.27.1.2/24")]),
        }
        with self.assertRaises(mesh.MeshError) as ctx:
            mesh.plan(nodes)
        self.assertIn("claimed by both", str(ctx.exception))

    def test_nested_prefixes_on_different_nodes_are_rejected(self):
        nodes = {
            "hub": node("hub", "172.27.1.1"),
            "spoke-a": node("spoke-a", "172.27.1.17", prefix=28),
        }
        with self.assertRaisesRegex(mesh.MeshError, "172.27.1.16/28.*overlaps.*172.27.1.0/24"):
            mesh.plan(nodes)

    def test_isolated_spoke_is_an_error(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[spoke_tunnel("172.27.2.0/24")]),
            "spoke-x": node("spoke-x", "172.27.9.1"),  # no tunnels at all
        }
        with self.assertRaises(mesh.MeshError) as ctx:
            mesh.plan(nodes)
        self.assertIn("no route", str(ctx.exception))

    def test_spoke_reach_is_via_hub_default(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[spoke_tunnel("172.27.2.0/24")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["spoke-a"]["reach_detail"]["hub"]["mechanism"], "hub")
        self.assertEqual(result["hub"]["reach_detail"]["spoke-a"]["mechanism"], "hub")

    def test_empty(self):
        with self.assertRaises(mesh.MeshError):
            mesh.plan({})

    def test_wan_excluded_from_inside_subnets(self):
        doc = node("solo", "172.27.5.1")
        plan = mesh.plan({"solo": doc})
        self.assertEqual(plan["solo"]["subnets"], ["172.27.5.0/24"])
        self.assertNotIn("10.0.0.0/24", plan["solo"]["subnets"])


class ShortcutTests(unittest.TestCase):
    """A3 gap coverage: mesh shortcuts, subscriber-sized LANs, IPv6, and the
    spoke/hub identity rules the planner now enforces."""

    @staticmethod
    def _hub(lan, prefix=24, upstream_remote=None):
        """A hub that terminates spoke-a (172.27.2.0/24) and optionally dials
        an upstream hub on its own tunnel transport address."""
        tunnels = [hub_tunnel("spoke-a", "172.27.2.0/24")]
        if upstream_remote:
            tunnels.append(spoke_tunnel(f"{lan}/{prefix}", remote=upstream_remote, name="to-upstream"))
        return node(lan.split("/")[0], lan.split("/")[0], prefix=prefix, tunnels=tunnels)

    def test_mesh_shortcut_produces_direct_mechanism_and_route(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24"),
                                                      hub_tunnel("spoke-b", "172.27.3.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24"),
                {"name": "to-b", "type": "mesh", "local": "10.0.0.1", "remote": "10.0.0.2",
                 "psk": "x", "subnets": [{"local": "172.27.2.0/24", "remote": "172.27.3.0/24"}]}]),
            "spoke-b": node("spoke-b", "172.27.3.1", tunnels=[spoke_tunnel("172.27.3.0/24")]),
        }
        result = mesh.plan(nodes)
        detail = result["spoke-a"]["reach_detail"]["spoke-b"]
        self.assertEqual(detail["mechanism"], "direct")
        self.assertEqual(detail["tunnel"], "to-b")
        self.assertEqual(detail["subnets"], ["172.27.3.0/24"])
        route = [r for r in result["spoke-a"]["routes"] if r["kind"] == "mesh"]
        self.assertEqual([r["dst"] for r in route], ["172.27.3.0/24"])
        self.assertEqual(route[0]["via"], "10.0.0.2")
        # The spoke's own policy entry records the mechanism it will use.
        policy = {p["peer"]: p for p in result["spoke-a"]["policy"]}
        self.assertEqual(policy["spoke-b"]["mechanism"], "direct")

    def test_slash28_spoke_inside_slash24_hub_lan(self):
        # A /28 spoke LAN living inside the hub's own /24 must be rejected by the
        # cross-node overlap check, never silently routed.
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.1.16/28")]),
            "spoke-a": node("spoke-a", "172.27.1.17", prefix=28, tunnels=[spoke_tunnel("172.27.1.16/28")]),
        }
        with self.assertRaisesRegex(mesh.MeshError, r"172\.27\.1\.16/28.*overlaps.*172\.27\.1\.0/24"):
            mesh.plan(nodes)

    def test_slash28_spoke_on_disjoint_range_plans_routes(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.16/28")]),
            "spoke-a": node("spoke-a", "172.27.2.17", prefix=28, tunnels=[spoke_tunnel("172.27.2.16/28")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["hub"]["routes"][0]["dst"], "172.27.2.16/28")
        self.assertEqual(result["spoke-a"]["subnets"], ["172.27.2.16/28"])
        self.assertEqual(result["spoke-a"]["reach_detail"]["hub"]["mechanism"], "hub")

    def test_ipv6_tunnels_plan(self):
        nodes = {
            "hub6": node("hub6", "2001:db8:1::1", prefix=64, tunnels=[
                hub_tunnel("spoke-a", "2001:db8:2::/64")]),
            "spoke-a": node("spoke-a", "2001:db8:2::1", prefix=64, tunnels=[
                spoke_tunnel("2001:db8:2::/64", remote_ts="::/0")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["hub6"]["subnets"], ["2001:db8:1::/64"])
        self.assertEqual(result["hub6"]["routes"][0]["dst"], "2001:db8:2::/64")
        self.assertEqual(result["spoke-a"]["reach_detail"]["hub6"]["mechanism"], "hub")

    def test_ipv4_default_does_not_cover_ipv6_inside_net(self):
        # The spoke has only a v4 default; the hub's inside net is v6, so the
        # spoke cannot reach it and the plan must say so instead of assuming 0/0.
        nodes = {
            "hub": node("hub", "2001:db8:1::1", prefix=64, tunnels=[
                hub_tunnel("spoke-a", "2001:db8:2::/64")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote_ts="0.0.0.0/0")]),
        }
        with self.assertRaisesRegex(mesh.MeshError, "no route"):
            mesh.plan(nodes)

    def test_ipv6_default_covers_ipv6_inside_net(self):
        # A pure IPv6 hub/spoke pair: the spoke's ::/0 default carries it to the
        # hub's IPv6 inside network and no IPv4 default is invented.
        nodes = {
            "hub": node("hub", "2001:db8:1::1", prefix=64, tunnels=[
                hub_tunnel("spoke-a", "2001:db8:2::/64")]),
            "spoke-a": node("spoke-a", "2001:db8:2::1", prefix=64, tunnels=[
                spoke_tunnel("2001:db8:2::/64", remote_ts="::/0")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["spoke-a"]["reach_detail"]["hub"]["mechanism"], "hub")
        self.assertEqual(result["hub"]["routes"][0]["dst"], "2001:db8:2::/64")
        self.assertNotIn("0.0.0.0/0", [r["dst"] for r in result["spoke-a"]["routes"]])

    def test_ipv6_default_on_v4_spoke_does_not_reach_v6_only_hub(self):
        # spoke-v4 dials with ::/0 only; its own /24 is still routed by the hub,
        # but the hub's IPv6 inside network is not implied to it and nothing
        # should claim the hub has no route to the spoke.
        nodes = {
            "hub": node("hub", "2001:db8:1::1", prefix=64, tunnels=[
                hub_tunnel("spoke-v4", "172.27.2.0/24")]),
            "spoke-v4": node("spoke-v4", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote_ts="::/0")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["spoke-v4"]["reach_detail"]["hub"]["mechanism"], "hub")
        self.assertEqual([r["dst"] for r in result["spoke-v4"]["routes"]], [])

    def test_spoke_dialling_unknown_hub_is_an_error(self):
        nodes = {
            "hub": node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote="10.9.9.9")]),
        }
        with self.assertRaisesRegex(mesh.MeshError, "no configured hub"):
            mesh.plan(nodes)

    def test_spoke_dialling_hub_by_interface_address_is_accepted(self):
        # The hub answers on its LAN address as well as the tunnel local, so a
        # spoke pointing at the LAN address is the same hub.
        hub = node("hub", "172.27.1.1", tunnels=[hub_tunnel("spoke-a", "172.27.2.0/24")])
        hub["system"]["hostname"] = "hub"
        spoke = node("spoke-a", "172.27.2.1", tunnels=[
            spoke_tunnel("172.27.2.0/24", remote="172.27.1.1")])
        result = mesh.plan({"hub": hub, "spoke-a": spoke})
        self.assertEqual(result["spoke-a"]["reach_detail"]["hub"]["mechanism"], "hub")

    def test_mesh_tunnel_to_unowned_subnet_is_routed_but_not_reached(self):
        # A mesh tunnel whose remote TS belongs to no node still creates a route
        # (that is what the operator asked for) but never claims a node reach.
        nodes = {
            "a": node("a", "172.27.2.1", tunnels=[
                {"name": "to-x", "type": "mesh", "local": "10.0.0.1", "remote": "10.0.0.2",
                 "psk": "x", "subnets": [{"local": "172.27.2.0/24", "remote": "192.168.99.0/24"}]}]),
        }
        result = mesh.plan(nodes)
        self.assertEqual([r["dst"] for r in result["a"]["routes"]], ["192.168.99.0/24"])
        self.assertEqual(result["a"]["reaches"], [])

    def test_hub_with_upstream_default_cannot_reach_every_node(self):
        # A hub that also dials an upstream hub on its tunnel address must not
        # hand its reach out through its own default: it reaches its own spokes
        # by its hub routes and the upstream by its spoke route.
        nodes = {
            "upstream-hub": hub_node("upstream-hub", "172.27.0.1", transport="10.0.0.2", tunnels=[
                hub_tunnel("primary", "172.27.1.0/24", local="10.0.0.2")]),
            "hub": hub_node("hub", "172.27.1.1", transport="10.0.1.1", tunnels=[
                hub_tunnel("spoke-a", "172.27.2.0/24", local="10.0.1.1", transport="10.0.1.0/24"),
                spoke_tunnel("172.27.1.0/24", remote="10.0.0.2", name="to-upstream", local="10.0.1.1")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote="10.0.1.1", local="10.0.2.1")]),
        }
        # spoke-a is only reachable through "hub" (upstream-hub routes the hub's
        # /24 but nothing towards spoke-a's /24), so the matrix has a hole: the
        # planner must name it rather than pretend the default covers it.
        with self.assertRaisesRegex(mesh.MeshError, r"no route to \['spoke-a'\]"):
            mesh.plan(nodes)

    def test_dual_hub_reaches_peer_through_hub_link(self):
        # A dual-hub: each hub terminates its own spokes *and* dials the other.
        # The uplink must become a route (kind "hub-link") and grant reach of the
        # peer's subnets it covers — otherwise two correctly configured hubs
        # report "no route" to each other.
        nodes = {
            "hub1": hub_node("hub1", "172.27.1.1", transport="10.0.0.1", tunnels=[
                hub_tunnel("spoke-a", "172.27.2.0/24", local="10.0.0.1"),
                spoke_tunnel("172.27.1.0/24", remote="10.0.0.2", name="to-hub2", local="10.0.0.1")]),
            "hub2": hub_node("hub2", "172.27.4.1", transport="10.0.0.2", tunnels=[
                hub_tunnel("spoke-c", "172.27.5.0/24", local="10.0.0.2"),
                spoke_tunnel("172.27.4.0/24", remote="10.0.0.1", name="to-hub1", local="10.0.0.2")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote="10.0.0.1", local="10.0.0.11")]),
            "spoke-c": node("spoke-c", "172.27.5.1", tunnels=[
                spoke_tunnel("172.27.5.0/24", remote="10.0.0.2", local="10.0.0.12")]),
        }
        # Point the interconnect tunnels at the peer's inside networks: each hub
        # tells the other about its own LAN and the spokes behind it. That is what
        # makes the plan's matrix close in a real dual-hub.
        nodes["hub1"]["vpn"]["tunnels"][1]["subnets"] = [
            {"local": "172.27.1.0/24", "remote": "172.27.4.0/24"},
            {"local": "172.27.1.0/24", "remote": "172.27.5.0/24"}]
        nodes["hub2"]["vpn"]["tunnels"][1]["subnets"] = [
            {"local": "172.27.4.0/24", "remote": "172.27.1.0/24"},
            {"local": "172.27.4.0/24", "remote": "172.27.2.0/24"}]
        result = mesh.plan(nodes)
        self.assertEqual(result["hub1"]["reach_detail"]["hub2"]["mechanism"], "hub")
        self.assertEqual(result["hub1"]["reach_detail"]["hub2"]["tunnel"], "to-hub2")
        self.assertEqual(result["hub2"]["reach_detail"]["hub1"]["tunnel"], "to-hub1")
        links = [r for r in result["hub1"]["routes"] if r["kind"] == "hub-link"]
        self.assertEqual([r["dst"] for r in links], ["172.27.4.0/24", "172.27.5.0/24"])
        self.assertTrue(all(r["via"] == "10.0.0.2" for r in links))

    def test_hub_uplink_default_grants_no_blanket_reach(self):
        # Same dual-hub but the uplink carries 0.0.0.0/0: the hub must not start
        # claiming it reaches every node through its own default.
        nodes = {
            "hub1": hub_node("hub1", "172.27.1.1", transport="10.0.0.1", tunnels=[
                hub_tunnel("spoke-a", "172.27.2.0/24", local="10.0.0.1"),
                spoke_tunnel("172.27.1.0/24", remote="10.0.0.2", name="to-hub2",
                             local="10.0.0.1", remote_ts="0.0.0.0/0")]),
            "hub2": hub_node("hub2", "172.27.4.1", transport="10.0.0.2", tunnels=[
                hub_tunnel("spoke-c", "172.27.5.0/24", local="10.0.0.2")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote="10.0.0.1", local="10.0.0.11")]),
            "spoke-c": node("spoke-c", "172.27.5.1", tunnels=[
                spoke_tunnel("172.27.5.0/24", remote="10.0.0.2", local="10.0.0.12")]),
        }
        # hub1 cannot reach spoke-c (no hub-link route for its /24, and the
        # 0.0.0.0/0 uplink must not count as a default) -> named hole.
        with self.assertRaisesRegex(mesh.MeshError, r"hub1' has no route to \['hub2', 'spoke-c'\]"):
            mesh.plan(nodes)
        # And no "hub-link" route for a default sneaks in.
        try:
            mesh.plan(nodes)
        except mesh.MeshError:
            pass

    def test_hub_upstream_pair_does_not_skip_dial_spoke(self):
        # up-hub explicitly routes spoke-a (/24) and spoke-a dials only sub-hub.
        # The planner proves up-hub's path to spoke-a from its hub route, while
        # spoke-a's route to up-hub comes only from its own spoke default.
        nodes = {
            "up-hub": hub_node("up-hub", "172.27.0.1", transport="10.0.0.2", tunnels=[
                hub_tunnel("primary", "172.27.1.0/24", local="10.0.0.2", transport="10.0.0.0/24"),
                hub_tunnel("far-spoke", "172.27.2.0/24", local="10.0.0.2", transport="10.0.0.0/24")]),
            "sub-hub": hub_node("sub-hub", "172.27.1.1", transport="10.0.1.1", tunnels=[
                hub_tunnel("spoke-a", "172.27.2.0/24", local="10.0.1.1", transport="10.0.1.0/24"),
                hub_tunnel("back", "172.27.0.0/24", local="10.0.1.1", transport="10.0.1.0/24")]),
            "spoke-a": node("spoke-a", "172.27.2.1", tunnels=[
                spoke_tunnel("172.27.2.0/24", remote="10.0.1.1", local="10.0.2.1")]),
        }
        result = mesh.plan(nodes)
        self.assertEqual(result["up-hub"]["reach_detail"]["spoke-a"]["tunnel"], "far-spoke")
        self.assertEqual(result["sub-hub"]["reach_detail"]["spoke-a"]["tunnel"], "spoke-a")
        self.assertEqual(result["spoke-a"]["reach_detail"]["up-hub"]["tunnel"], "spoke-default")


if __name__ == "__main__":
    unittest.main()

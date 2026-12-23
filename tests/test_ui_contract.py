"""Pins the part of the form contract that does not need a browser.

The page loads a document, drops the ``_warnings`` annotation schema.validate
writes, and omits empty lists it owns. Those two rules are what keep a
round-trip from committing an annotation or staging an empty section the
operator never touched. The same rules are implemented in ui/model.js; this
test is the Python side, so CI without node still catches a regression in
the rule itself.
"""
import json
import unittest
from pathlib import Path

from oeg import schema
from oeg.store import _persistable

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples"

# Lists the form owns. An empty one is "the operator added nothing", so it is
# dropped. A non-empty one, and every key not listed here, is kept. This tuple
# is mirrored by ui/model.js OWNED_EMPTY; keep the two identical.
OWNED_EMPTY = (
    ("system", "ntp"), ("interfaces",), ("routes",),
    ("dhcp", "scopes"), ("dns", "forwarders"), ("dns", "records"),
    ("firewall", "zones"), ("firewall", "policies"), ("firewall", "nat"),
    ("vpn", "tunnels"),
    ("routing", "bgp", "advertise"), ("routing", "bgp", "peers"),
    ("routing", "ospf", "areas"), ("routing", "bfd", "peers"),
    ("ha", "vrrp"), ("link_monitor",),
    ("monitoring", "snmp", "managers"), ("logging", "syslog"),
)


def prune_empty(doc):
    for path in OWNED_EMPTY:
        cursor = doc
        for key in path[:-1]:
            cursor = cursor.get(key) if isinstance(cursor, dict) else None
        if isinstance(cursor, dict) and cursor.get(path[-1]) == []:
            del cursor[path[-1]]
    system = doc.get("system")
    if isinstance(system, dict) and not system:
        del doc["system"]
    for key in ("dhcp", "dns", "firewall", "vpn", "ha", "monitoring", "logging"):
        if isinstance(doc.get(key), dict) and not doc[key]:
            del doc[key]
    routing = doc.get("routing")
    if isinstance(routing, dict):
        for key in ("bgp", "ospf", "bfd"):
            if isinstance(routing.get(key), dict) and not routing[key]:
                del routing[key]
        if not routing:
            del doc["routing"]
    diagnostics = doc.get("diagnostics")
    if isinstance(diagnostics, dict):
        for key in ("capture", "tftp"):
            if isinstance(diagnostics.get(key), dict) and not diagnostics[key]:
                del diagnostics[key]
        if not diagnostics:
            del doc["diagnostics"]
    auth = doc.get("auth")
    if isinstance(auth, dict):
        for key in ("radius", "portal"):
            if isinstance(auth.get(key), dict) and not auth[key]:
                del auth[key]
        if not auth:
            del doc["auth"]
    return doc


def form_serialize(doc):
    return prune_empty(_persistable(json.loads(json.dumps(doc))))


class FormContractTests(unittest.TestCase):
    def test_examples_round_trip(self):
        checked = 0
        for path in sorted(EXAMPLES.glob("*.json")):
            raw = json.loads(path.read_text())
            # Scenario files are a topology, not a single gateway document.
            if "nodes" in raw or "scenario" in raw:
                continue
            serialized = form_serialize(raw)
            self.assertNotIn("_warnings", serialized, path.name)
            schema.validate(serialized)
            checked += 1
        self.assertGreaterEqual(checked, 1)

    def test_empty_owned_lists_are_dropped_and_unknown_keys_kept(self):
        doc = {
            "system": {"hostname": "oeg", "timezone": "UTC", "ntp": []},
            "interfaces": [],
            "routes": [],
            "logging": {"flows": {"collector": "192.0.2.9", "port": 2055}},
            "_warnings": ["not configuration"],
        }
        out = form_serialize(doc)
        self.assertNotIn("ntp", out["system"])
        self.assertNotIn("interfaces", out)
        self.assertNotIn("routes", out)
        self.assertNotIn("_warnings", out)
        self.assertEqual(out["logging"]["flows"]["collector"], "192.0.2.9")

    def test_empty_containers_are_dropped(self):
        # An opened-but-untouched section renders an empty object. Staging that
        # would hand the schema "bgp": {} and be rejected, so it is omitted.
        doc = {
            "system": {"hostname": "oeg", "timezone": "UTC"},
            "interfaces": [{"name": "wan1", "device": "eth0", "address": "192.0.2.1",
                            "prefix": 24, "role": "wan"}],
            "dhcp": {"scopes": []},
            "routing": {"bgp": {}, "ospf": {"areas": []}},
            "diagnostics": {"capture": {}, "tftp": {}},
            "auth": {"radius": {}, "portal": {}},
        }
        out = form_serialize(doc)
        self.assertNotIn("dhcp", out)
        self.assertNotIn("routing", out)
        self.assertNotIn("diagnostics", out)
        self.assertNotIn("auth", out)
        schema.validate(out)

    def test_warnings_annotation_is_stripped_before_write(self):
        doc = json.loads((EXAMPLES / "hub.json").read_text())
        schema.validate(doc)
        self.assertIn("_warnings", doc)
        self.assertNotIn("_warnings", _persistable(doc))
        self.assertIn("_warnings", doc)

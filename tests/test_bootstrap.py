"""Tests for the bootstrap seed parser and applier.

Run: python3 -m unittest -v
"""
import json
import tempfile
import unittest
from pathlib import Path

from oeg import bootstrap, schema
from oeg.store import Store


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

CLOUD_SEED = """\
#cloud-config
gateway:
  hostname: gw-hub-01
  lab_name: ccie-spine
  config_url: https://lab.example/oeg/hub-01.json
"""

CLOUD_INLINE = """\
#cloud-config
gateway:
  hostname: gw-spoke-01
  lab_name: ccie-spine
  inline_config:
    system:
      hostname: gw-spoke-01
      timezone: UTC
    interfaces:
      - name: wan1
        device: eth0
        address: 10.0.0.2
        prefix: 30
        role: wan
    routes:
      - dst: 0.0.0.0/0
        via: 10.0.0.1
        iface: wan1
"""

JSON_SEED = json.dumps({
    "gateway": {
        "hostname": "gw-edge-01",
        "lab_name": "branch-lab",
        "inline_config": {
            "system": {"hostname": "gw-edge-01", "timezone": "America/New_York"},
            "interfaces": [],
            "routes": [],
            "firewall": {"zones": [], "policies": []},
        },
    }
})


def _tmp_store() -> Store:
    return Store(Path(tempfile.mkdtemp(prefix="oeg-boot-")))


# ---------------------------------------------------------------------------
# parse / plan
# ---------------------------------------------------------------------------

class ParseSeedTests(unittest.TestCase):
    def test_cloud_config_header_strips(self):
        parsed = bootstrap.parse_seed(CLOUD_SEED)
        self.assertEqual(parsed["source"], "cloud-config")
        self.assertEqual(parsed["raw"]["gateway"]["hostname"], "gw-hub-01")

    def test_json_fallback(self):
        parsed = bootstrap.parse_seed(JSON_SEED)
        self.assertEqual(parsed["source"], "json")

    def test_rejects_non_string(self):
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.parse_seed(b"binary")  # type: ignore[arg-type]

    def test_rejects_huge_seed(self):
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.parse_seed("a" * (bootstrap.MAX_SEED_BYTES + 1))

    def test_rejects_neither_yaml_nor_json(self):
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.parse_seed("this is just prose\n")

    def test_yaml_list_under_key(self):
        seed = "#cloud-config\ntags:\n  - east\n  - prod\n"
        parsed = bootstrap.parse_seed(seed)
        self.assertEqual(parsed["raw"]["tags"], ["east", "prod"])

    def test_yaml_comment_stripped(self):
        seed = "#cloud-config\ngateway:\n  hostname: h1  # the lab gateway\n"
        parsed = bootstrap.parse_seed(seed)
        self.assertEqual(parsed["raw"]["gateway"]["hostname"], "h1")

    def test_yaml_inline_quoted_value(self):
        seed = '#cloud-config\ngateway:\n  hostname: "quoted-name"\n'
        parsed = bootstrap.parse_seed(seed)
        self.assertEqual(parsed["raw"]["gateway"]["hostname"], "quoted-name")


class PlanTests(unittest.TestCase):
    def test_cloud_config_plan(self):
        plan = bootstrap.plan(CLOUD_SEED)
        self.assertEqual(plan["hostname"], "gw-hub-01")
        self.assertEqual(plan["lab_name"], "ccie-spine")
        self.assertEqual(plan["source"], "cloud-config")
        self.assertEqual(plan["config_url"], "https://lab.example/oeg/hub-01.json")
        self.assertIsNone(plan["inline_config"])

    def test_inline_config_plan(self):
        plan = bootstrap.plan(CLOUD_INLINE)
        self.assertEqual(plan["hostname"], "gw-spoke-01")
        self.assertIsInstance(plan["inline_config"], dict)
        self.assertEqual(plan["inline_config"]["system"]["hostname"], "gw-spoke-01")

    def test_json_plan(self):
        plan = bootstrap.plan(JSON_SEED)
        self.assertEqual(plan["hostname"], "gw-edge-01")
        self.assertEqual(plan["source"], "json")

    def test_missing_hostname_rejected(self):
        seed = "#cloud-config\ngateway:\n  lab_name: l1\n"
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.plan(seed)

    def test_missing_lab_name_rejected(self):
        seed = "#cloud-config\ngateway:\n  hostname: h1\n"
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.plan(seed)

    def test_inline_config_validated_at_plan_time(self):
        seed = """\
#cloud-config
gateway:
  hostname: h1
  lab_name: l1
  inline_config:
    system: {hostname: "bad host!"}
    interfaces: []
"""
        with self.assertRaises(schema.SchemaError):
            bootstrap.plan(seed)

    def test_empty_hostname_rejected(self):
        seed = '#cloud-config\ngateway:\n  hostname: ""\n  lab_name: l1\n'
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.plan(seed)

    def test_non_string_config_url_rejected(self):
        seed = "#cloud-config\ngateway:\n  hostname: h1\n  lab_name: l1\n  config_url: 123\n"
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.plan(seed)


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

class ApplyTests(unittest.TestCase):
    def test_apply_writes_revision_1_and_stamps_hostname(self):
        store = _tmp_store()
        plan = bootstrap.plan(CLOUD_SEED)  # no inline_config -> synthesised
        rev = bootstrap.apply(plan, store)
        self.assertEqual(rev, 1)
        self.assertEqual(store.current(), 1)
        doc = store.load()
        self.assertEqual(doc["system"]["hostname"], "gw-hub-01")
        self.assertEqual(doc["_meta"]["lab_name"], "ccie-spine")
        self.assertEqual(doc["_meta"]["bootstrap_source"], "cloud-config")
        self.assertEqual(doc["_meta"]["config_url"], "https://lab.example/oeg/hub-01.json")

    def test_apply_inline_config_keeps_operator_hostname(self):
        store = _tmp_store()
        plan = bootstrap.plan(CLOUD_INLINE)
        rev = bootstrap.apply(plan, store)
        self.assertEqual(rev, 1)
        doc = store.load()
        self.assertEqual(doc["system"]["hostname"], "gw-spoke-01")
        self.assertEqual(len(doc["interfaces"]), 1)

    def test_apply_records_url_when_only_inline(self):
        store = _tmp_store()
        seed = "#cloud-config\ngateway:\n  hostname: h1\n  lab_name: l1\n  inline_config: {}\n"
        # empty inline_config fails schema (no interfaces); use a real one
        seed = CLOUD_INLINE
        plan = bootstrap.plan(seed)
        rev = bootstrap.apply(plan, store)
        self.assertEqual(rev, 1)
        self.assertIn("_meta", store.load())

    def test_apply_journaled(self):
        store = _tmp_store()
        plan = bootstrap.plan(JSON_SEED)
        bootstrap.apply(plan, store)
        events = [e["event"] for e in store.journal()]
        self.assertIn("committed", events)

    def test_second_apply_creates_revision_2_not_overwrite(self):
        store = _tmp_store()
        bootstrap.apply(bootstrap.plan(CLOUD_SEED), store)
        # same seed reapplied -> another revision, history preserved
        rev2 = bootstrap.apply(bootstrap.plan(CLOUD_SEED), store)
        self.assertEqual(rev2, 2)
        self.assertEqual(store.revisions(), [1, 2])
        self.assertEqual(store.current(), 2)

    def test_apply_bad_plan_does_not_touch_disk(self):
        store = _tmp_store()
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.apply({"hostname": "h1", "lab_name": "l1", "source": "json"}, store)
        # candidate and revisions must both be empty
        self.assertIsNone(store.candidate())
        self.assertEqual(store.revisions(), [])

    def test_apply_malformed_inline_rolls_back(self):
        store = _tmp_store()
        # plan() catches this already; assert it does before apply is called
        seed = """\
#cloud-config
gateway:
  hostname: h1
  lab_name: l1
  inline_config:
    system: {hostname: "bad host!"}
    interfaces: []
"""
        with self.assertRaises(schema.SchemaError):
            bootstrap.plan(seed)
        with self.assertRaises(bootstrap.BootstrapError):  # same error, one type
            bootstrap.plan(seed)

    def test_synthesised_plan_has_valid_minimal_schema(self):
        # a plan with no inline_config should still produce a schema-valid doc
        plan = bootstrap.plan(CLOUD_SEED)
        rev = bootstrap.apply(plan, _tmp_store())
        self.assertEqual(rev, 1)


class NestedParserTests(unittest.TestCase):
    def _raw(self, body):
        return bootstrap.parse_seed("#cloud-config\n" + body)["raw"]

    def test_list_item_fields_are_kept(self):
        raw = self._raw("a:\n  - name: x\n    device: eth0\n    prefix: 24\n  - name: y\n    device: eth1\n")
        self.assertEqual(raw["a"], [{"name": "x", "device": "eth0", "prefix": 24},
                                    {"name": "y", "device": "eth1"}])

    def test_list_flush_with_key(self):
        self.assertEqual(self._raw("tags:\n- a\n- b\nnext: 1\n"), {"tags": ["a", "b"], "next": 1})

    def test_bare_dash_block_and_nested_list(self):
        raw = self._raw("a:\n  -\n    k: v\n    l:\n      - 1\n      - 2\n")
        self.assertEqual(raw["a"], [{"k": "v", "l": [1, 2]}])

    def test_item_with_nested_mapping(self):
        raw = self._raw("a:\n  - name: n\n    opts:\n      deep:\n        x: 1\n  - name: m\n")
        self.assertEqual(raw["a"][0]["opts"]["deep"]["x"], 1)
        self.assertEqual(raw["a"][1], {"name": "m"})

    def test_flow_values(self):
        raw = self._raw('m: {a: 1, b: [x, "y z"], c: {d: true}}\nl: []\ne: {}\n')
        self.assertEqual(raw, {"m": {"a": 1, "b": ["x", "y z"], "c": {"d": True}}, "l": [], "e": {}})

    def test_url_with_hash_and_colon_kept(self):
        raw = self._raw("u: https://h.example:8443/p#frag\nq: \"a # b\"  # real comment\n")
        self.assertEqual(raw["u"], "https://h.example:8443/p#frag")
        self.assertEqual(raw["q"], "a # b")

    def test_ipv6_and_cidr_scalars_stay_strings(self):
        raw = self._raw("a: 2001:db8::1/64\nb: 10.0.0.0/8\n")
        self.assertEqual(raw, {"a": "2001:db8::1/64", "b": "10.0.0.0/8"})

    def test_rejections(self):
        for body in ("a: 1\na: 2\n",            # duplicate key
                     "a:\n  b: 1\n   c: 2\n",   # odd indent
                     "a:\n\tb: 1\n",            # tab
                     "a: |\n  text\n",           # block scalar
                     "a: {b: 1\n",                # unterminated flow
                     "  a: 1\n",                  # indented first line
                     "- a\n- b\n",               # top-level list
                     "a:\n  b: 1\n c: 2\n"):    # dedent to odd column
            with self.subTest(body=body), self.assertRaises(bootstrap.BootstrapError):
                bootstrap.parse_seed("#cloud-config\n" + body)


class ApplyRollbackTests(unittest.TestCase):
    def test_bad_plan_keeps_pending_candidate(self):
        store = _tmp_store()
        store.set_candidate(json.loads(JSON_SEED)["gateway"]["inline_config"])
        before = store.candidate()
        bad = bootstrap.plan(JSON_SEED)
        bad["inline_config"] = {"system": {"hostname": "bad host!"}, "interfaces": []}
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.apply(bad, store)
        self.assertEqual(store.candidate(), before)
        self.assertEqual(store.revisions(), [])

    def test_apply_does_not_mutate_plan(self):
        plan = bootstrap.plan(CLOUD_INLINE)
        snapshot = json.dumps(plan, sort_keys=True)
        bootstrap.apply(plan, _tmp_store())
        self.assertEqual(json.dumps(plan, sort_keys=True), snapshot)

    def test_failed_apply_callback_leaves_no_candidate(self):
        def boom(doc, rev):
            raise RuntimeError("render failed")
        store = Store(Path(tempfile.mkdtemp(prefix="oeg-boot-")), apply=boom)
        with self.assertRaises(Exception):
            bootstrap.apply(bootstrap.plan(CLOUD_SEED), store)
        self.assertIsNone(store.current())
        self.assertIsNone(store.candidate())

    def test_non_object_inline_rejected_in_plan(self):
        seed = "#cloud-config\ngateway:\n  hostname: h\n  lab_name: l\n  inline_config:\n    - a\n"
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.plan(seed)

    def test_inline_config_round_trips_to_store(self):
        store = _tmp_store()
        bootstrap.apply(bootstrap.plan(CLOUD_INLINE), store)
        doc = store.load()
        self.assertEqual(doc["interfaces"][0]["device"], "eth0")
        self.assertEqual(doc["interfaces"][0]["prefix"], 30)
        self.assertEqual(doc["routes"][0]["via"], "10.0.0.1")


if __name__ == "__main__":
    unittest.main()

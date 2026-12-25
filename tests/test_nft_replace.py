"""Loading a new ruleset must remove what the previous one allowed.

Runs real nft in a private user+network namespace; skips where that is not
available. The host ruleset is never touched.
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from oeg import render

ROOT = Path(__file__).resolve().parents[1]
NS = ["unshare", "-Urn"]


def available():
    if not (shutil.which("nft") and shutil.which("unshare")):
        return False
    return subprocess.run(NS + ["nft", "list", "tables"], capture_output=True).returncode == 0


@unittest.skipUnless(available(), "needs nft in a user+network namespace")
class RulesetReplaceTests(unittest.TestCase):
    def test_removed_policy_and_nat_disappear(self):
        seed = json.loads((ROOT / "image/overlay/etc/oeg/seed.json").read_text())
        base = seed["gateway"]["inline_config"]
        wide = json.loads(json.dumps(base))
        wide["firewall"]["policies"].append(
            {"name": "ssh", "from": "lan", "to": "wan", "action": "accept",
             "services": [{"proto": "tcp", "port": 2222}]})
        wide["firewall"]["nat"] = [{"from": "lan", "to": "wan", "action": "masquerade"}]
        narrow = json.loads(json.dumps(base))
        narrow["firewall"]["nat"] = []
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "a.nft", Path(tmp) / "b.nft"
            first.write_text(render.nftables(wide))
            second.write_text(render.nftables(narrow))
            script = ('nft add table ip unrelated && nft -f "$1" && nft -f "$1" && '
                      'nft list ruleset && echo ---- && nft -f "$2" && nft list ruleset')
            out = subprocess.run(NS + ["sh", "-c", script, "sh", str(first), str(second)],
                                 capture_output=True, text=True, check=True).stdout
        before, after = out.split("----")
        self.assertEqual(before.count("dport 2222"), 1, "reload duplicated rules")
        self.assertIn("masquerade", before)
        self.assertNotIn("dport 2222", after)
        self.assertNotIn("masquerade", after)
        self.assertIn("table ip unrelated", after)


if __name__ == "__main__":
    unittest.main()

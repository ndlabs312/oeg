"""The real GUI in a real browser. Skips without node and chromium."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from oeg import api, bootstrap
from oeg.store import Store

ROOT = Path(__file__).resolve().parents[1]
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser")
NODE = shutil.which("node")


@unittest.skipUnless(CHROMIUM and NODE, "needs node and chromium")
class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        work = Path(tmp.name)
        store = Store(work / "state")
        seed = (ROOT / "image/overlay/etc/oeg/seed.json").read_text()
        bootstrap.apply(bootstrap.plan(seed), store)
        server = api.Server(("127.0.0.1", 0), store, "test-token")
        cls.addClassCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        examples = work / "examples.json"
        examples.write_text(json.dumps({
            path.name: json.loads(path.read_text())
            for path in (ROOT / "examples").glob("*.json")
            if not path.name.startswith("scenario_")}))
        # Chromium may still be flushing its profile as it exits.
        profile = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, profile, ignore_errors=True)
        result = subprocess.run(
            [NODE, str(ROOT / "tests/ui_browser.mjs"),
             f"http://127.0.0.1:{server.server_address[1]}/", "test-token",
             profile, str(examples)],
            capture_output=True, text=True, timeout=90,
            env={**os.environ, "CHROMIUM": CHROMIUM})
        if result.returncode:
            raise AssertionError(result.stderr[-3000:])
        cls.seen = json.loads(result.stdout)

    def test_connect_loads_the_gateway_configuration(self):
        self.assertEqual(self.seen["loaded"], [1, 2, False])

    def test_rendering_does_not_change_the_document(self):
        self.assertEqual(self.seen["changedByRender"], [])

    def test_scalar_list_add_edit_remove(self):
        self.assertEqual(self.seen["scalarList"], [1, "192.0.2.9", 0, False])

    def test_added_policy_is_shown_and_blocks_commit(self):
        self.assertEqual(self.seen["objectList"], [1, True])

    def test_add_in_an_absent_section(self):
        self.assertEqual(self.seen["emptySections"], [1, 1])

    def test_edit_stage_commit(self):
        self.assertEqual(self.seen["commit"], [True, 2, [8443, 443]])


if __name__ == "__main__":
    unittest.main()

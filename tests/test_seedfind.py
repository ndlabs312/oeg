"""Tests for seed discovery and store locking. Run: python3 -m unittest -v"""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from oeg import seedfind
from oeg.store import Store

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "hub.json"


def example() -> dict:
    return json.loads(EXAMPLE.read_text())


class SeedFindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("OEG_SEED", None)

    def test_explicit_path_wins(self):
        seed = self.dir / "seed.json"
        seed.write_text('{"system":{"hostname":"x"}}')
        text, source = seedfind.discover(seed)
        self.assertIn("x", text)
        self.assertTrue(source.startswith("explicit:"))

    def test_dhcp_bootfile_with_oeg_scheme(self):
        leases = self.dir / "dnsmasq.leases"
        leases.write_text(
            "1700000000 aa:bb:cc:dd:ee:ff 10.0.0.5 node *\n"
            "dhcp-option=67,oeg://file:/etc/oeg/hub.json\n"
        )
        url = seedfind.from_lease_files((self.dir,))
        self.assertEqual(url, "file:/etc/oeg/hub.json")

    def test_dhcp_bootfile_without_oeg_scheme_ignored(self):
        leases = self.dir / "dnsmasq.leases"
        leases.write_text("dhcp-option=67,http://example.invalid/seed\n")
        self.assertIsNone(seedfind.from_lease_files((self.dir,)))

    def test_dhcp_bootfile_rejects_bad_scheme(self):
        leases = self.dir / "dnsmasq.leases"
        leases.write_text("dhcp-option=67,oeg://ftp://evil.example/seed\n")
        with self.assertRaises(ValueError):
            seedfind.from_lease_files((self.dir,))

    def test_env_path_beats_dhcp(self):
        seed = self.dir / "env-seed.json"
        seed.write_text('{"system":{"hostname":"envhost"}}')
        os.environ["OEG_SEED"] = str(seed)
        text, source = seedfind.discover(None, lease_dirs=(self.dir,))
        self.assertIn("envhost", text)
        self.assertTrue(source.startswith("env:"))

    def test_env_url_picks_http_branch(self):
        os.environ["OEG_SEED"] = "http://127.0.0.1:9/seed.json"
        tried = {}
        original = seedfind.fetch

        def fake(url, timeout=10.0):
            tried["url"] = url
            return "{}"
        seedfind.fetch = fake
        try:
            text, source = seedfind.discover(None, lease_dirs=())
        finally:
            seedfind.fetch = original
        self.assertEqual(tried["url"], "http://127.0.0.1:9/seed.json")
        self.assertTrue(source.startswith("env-url:"))

    def test_nothing_found_raises(self):
        cwd = Path.cwd()
        with self.assertRaises(seedfind.SeedNotFound):
            seedfind.discover(None, lease_dirs=(self.dir,))
        self.assertEqual(Path.cwd(), cwd)

    def test_loopback_helper(self):
        self.assertTrue(seedfind.is_loopback_url("http://127.0.0.1:8000/x"))
        self.assertTrue(seedfind.is_loopback_url("http://localhost/x"))
        self.assertFalse(seedfind.is_loopback_url("http://10.0.0.1/x"))


class StoreLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_file_created(self):
        store = Store(self.root, clock=lambda: 0.0)
        store.set_candidate(example())
        self.assertTrue((self.root / ".lock").exists())

    def test_reentrant_inside_commit(self):
        # commit() calls set_current() and _journal() while holding the lock;
        # it must not deadlock.
        applied = []
        store = Store(self.root, apply=lambda d, r: applied.append(r), clock=lambda: 0.0)
        store.set_candidate(example())
        self.assertEqual(store.commit(), 1)
        self.assertEqual(applied, [1])

    def test_reader_does_not_block_after_writer_releases(self):
        store = Store(self.root, clock=lambda: 0.0)
        store.set_candidate(example())
        store.commit()
        self.assertEqual(store.load()["system"]["hostname"], "oeg-hub")

    def test_two_store_objects_share_state(self):
        a = Store(self.root, clock=lambda: 0.0)
        a.set_candidate(example())
        a.commit()
        b = Store(self.root, clock=lambda: 0.0)
        self.assertEqual(b.current(), 1)
        self.assertEqual(b.load()["system"]["hostname"], "oeg-hub")

    def test_shared_instance_reader_waits_for_failed_apply(self):
        applying = threading.Event()
        release = threading.Event()
        reading = threading.Event()
        observed = []
        failures = []

        def reject(doc, rev):
            applying.set()
            release.wait(5)
            raise ValueError("rejected")

        store = Store(self.root, apply=reject)
        store.set_candidate(example())

        def commit():
            try:
                store.commit()
            except RuntimeError as exc:
                failures.append(str(exc))

        def read():
            reading.set()
            observed.append(store.current())

        writer = threading.Thread(target=commit, daemon=True)
        reader = threading.Thread(target=read, daemon=True)
        writer.start()
        try:
            self.assertTrue(applying.wait(2))
            reader.start()
            self.assertTrue(reading.wait(2))
            reader.join(0.1)
            self.assertTrue(reader.is_alive())
        finally:
            release.set()
            writer.join(2)
            if reader.ident is not None:
                reader.join(2)

        self.assertFalse(writer.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertEqual(observed, [None])
        self.assertEqual(len(failures), 1)
        self.assertIn("rejected", failures[0])


if __name__ == "__main__":
    unittest.main()

"""Tests for configd's commit-time preflight checks (dnsmasq/keepalived/chronyd).

The checks are skip-if-absent (matching deploy), fail-if-present-and-rejecting.
nft/vtysh are out of scope here — they have their own coverage — and snmpd/
hsflowd are intentionally unchecked (no one-shot --check mode).

Run: python3 -m unittest tests.test_configd_preflight
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oeg import configd


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)
        # Render a document with DHCP/DNS/VRRP/NTP so all three preflight files
        # exist; otherwise the "not configured -> skip" path masks the check.
        for name in ("dnsmasq.conf", "keepalived.conf", "chrony.conf"):
            (self.staging / name).write_text("# rendered\n")
        self.tools = {"dnsmasq": "/usr/bin/dnsmasq",
                      "keepalived": "/usr/sbin/keepalived",
                      "chronyd": "/usr/sbin/chronyd"}
        self.calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self):
        with mock.patch.object(configd.shutil, "which", side_effect=self.tools.get), \
             mock.patch.object(configd.subprocess, "run", side_effect=self._fake_run):
            return configd._check_rendered(self.staging, has_bgp=False)

    def _fake_run(self, cmd, **kw):
        self.calls.append(list(cmd))
        return FakeProc(0)

    def test_absent_tools_are_skipped(self):
        self.tools.clear()
        results = self._run()
        # no "passed" lines for the three daemons, no crash
        self.assertFalse(any("config passed" in r for r in results))

    def test_present_tools_run_and_pass(self):
        results = self._run()
        self.assertIn("dnsmasq config passed", results)
        self.assertIn("keepalived config passed", results)
        self.assertIn("chronyd config passed", results)
        # each was invoked with its own rendered file
        names = [c[0] for c in self.calls]
        self.assertEqual(names.count("dnsmasq"), 1)
        self.assertEqual(names.count("keepalived"), 1)
        self.assertEqual(names.count("chronyd"), 1)

    def test_chronyd_uses_print_not_timeout_flag(self):
        # Regression against the bug where `-t` (a timeout taking an argument)
        # was used instead of `-p` (print config and exit). `-t` would consume
        # `-f FILE` as its argument and fail on a real guest.
        self._run()
        chronyd = [c for c in self.calls if c[0] == "chronyd"]
        self.assertEqual(len(chronyd), 1)
        self.assertIn("-p", chronyd[0])
        self.assertNotIn("-t", chronyd[0])

    def test_rejecting_tool_raises(self):
        def fail(cmd, **kw):
            self.calls.append(list(cmd))
            if cmd[0] == "keepalived":
                return FakeProc(1, stderr="syntax error")
            return FakeProc(0)
        with mock.patch.object(configd.shutil, "which", side_effect=self.tools.get), \
             mock.patch.object(configd.subprocess, "run", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "keepalived validation failed"):
                configd._check_rendered(self.staging, has_bgp=False)

    def test_not_configured_file_skips_check(self):
        # remove dnsmasq.conf so the dnsmasq check is skipped even though the
        # tool is "present"
        (self.staging / "dnsmasq.conf").unlink()
        results = self._run()
        self.assertNotIn("dnsmasq config passed", results)
        self.assertIn("keepalived config passed", results)


if __name__ == "__main__":
    unittest.main()

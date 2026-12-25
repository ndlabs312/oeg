"""Operator input that reaches a root-loaded config file or a command line."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oeg import capture, schema

ROOT = Path(__file__).resolve().parents[1]


class PresharedKeyTests(unittest.TestCase):
    def document(self, psk):
        doc = json.loads((ROOT / "examples/hub.json").read_text())
        doc["vpn"]["tunnels"][0]["psk"] = psk
        return doc

    def test_key_cannot_break_out_of_the_swanctl_string(self):
        for psk in ('a"b', "a\\b", "a\nb", "a\rb", "a\x00b", 12345):
            with self.subTest(psk=psk), self.assertRaises(schema.SchemaError):
                schema.validate(self.document(psk))

    def test_ordinary_punctuation_is_accepted(self):
        schema.validate(self.document("Correct horse #9 {}=;!$'"))


class CaptureArgumentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = capture.CaptureManager(Path(tmp.name))
        patches = [mock.patch.object(capture.CaptureManager, "_resolve_tcpdump", return_value="tcpdump"),
                   mock.patch.object(capture.subprocess, "Popen")]
        self.popen = [patch.start() for patch in patches][1]
        self.addCleanup(mock.patch.stopall)
        self.popen.return_value.pid = 999999

    def test_bad_interface_or_filter_launches_nothing(self):
        for interface, expression in (("../../x", None), ("-zfoo", None), ("eth0\n", None),
                                      ("a" * 16, None), ("eth0", "-zfoo"), ("eth0", "  -r/x")):
            with self.subTest(interface=interface, filter=expression), \
                    self.assertRaises(capture.CaptureError):
                self.manager.start(interface, expression)
        self.popen.assert_not_called()

    def test_argv_separates_filter_and_sizes_in_millions_of_bytes(self):
        self.manager.start("eth0.10", "tcp port 443")
        argv = self.popen.call_args[0][0]
        self.assertEqual(argv[-2:], ["--", "tcp port 443"])
        self.assertEqual(argv[argv.index("-C") + 1], "10")


if __name__ == "__main__":
    unittest.main()

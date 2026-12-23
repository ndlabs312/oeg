"""Tests for Tier 3 item 3.2: packet capture and TFTP diagnostics.

The capture manager is tested with tcpdump mocked out (no real interface
capture); the schema/render paths are exercised directly, and the API capture
endpoints are tested against the loopback server with the capture launch stubbed.

Run: python3 -m unittest tests.test_tier3
"""
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from oeg import render, schema
from oeg.capture import CaptureManager, CaptureError, CaptureState
from oeg.store import Store

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


class DiagnosticsSchemaTests(unittest.TestCase):
    def test_capture_defaults_valid(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "diagnostics": {"capture": {"max_files": 10, "max_bytes": 10485760}}}
        schema.validate(doc)  # no raise

    def test_capture_max_files_bounds(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "diagnostics": {"capture": {"max_files": 0}}}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)

    def test_capture_max_bytes_minimum(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "diagnostics": {"capture": {"max_bytes": 100}}}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)

    def test_tftp_root_must_be_absolute(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "diagnostics": {"tftp": {"root": "relative/path"}}}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)


class TftpRenderTests(unittest.TestCase):
    def test_tftp_renders_enable_and_root(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "diagnostics": {"tftp": {"root": "/srv/tftp"}}}
        text = render.dnsmasq(schema.validate(doc))
        self.assertIn("enable-tftp", text)
        self.assertIn("tftp-root=/srv/tftp", text)

    def test_no_tftp_no_dnsmasq(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": []}
        self.assertIsNone(render.dnsmasq(schema.validate(doc)))


class CaptureManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _manager(self):
        return CaptureManager(self.state)

    def test_status_idle_initially(self):
        mgr = self._manager()
        self.assertFalse(mgr.status().running)

    def test_start_requires_tcpdump(self):
        mgr = self._manager()
        with mock.patch("oeg.capture.CaptureManager._resolve_tcpdump",
                        side_effect=CaptureError("tcpdump not installed")):
            with self.assertRaises(CaptureError):
                mgr.start("eth0")

    def test_start_writes_pid_and_reports_running(self):
        mgr = self._manager()
        fake = mock.MagicMock()
        fake.pid = 4242
        fake.poll.return_value = None
        with mock.patch("oeg.capture.CaptureManager._resolve_tcpdump",
                        return_value="/usr/bin/tcpdump"), \
             mock.patch("oeg.capture.subprocess.Popen", return_value=fake):
            st = mgr.start("eth0", "tcp port 80")
        self.assertTrue(st.running)
        self.assertEqual(st.pid, 4242)
        self.assertIn("eth0-", st.path)
        self.assertTrue(mgr.pid_file.is_file())

    def test_stop_signals_and_clears(self):
        mgr = self._manager()
        fake = mock.MagicMock()
        fake.pid = 4242
        fake.poll.return_value = 0  # already exited
        with mock.patch("oeg.capture.CaptureManager._resolve_tcpdump",
                        return_value="/usr/bin/tcpdump"), \
             mock.patch("oeg.capture.subprocess.Popen", return_value=fake):
            mgr.start("eth0")
        # status sees a stale pid file for 4242; make _pid_alive always False
        with mock.patch("oeg.capture._pid_alive", return_value=False):
            st = mgr.stop()
        self.assertFalse(st.running)
        self.assertFalse(mgr.pid_file.exists())

    def test_pid_file_used_as_argv_not_shell(self):
        mgr = self._manager()
        fake = mock.MagicMock()
        fake.pid = 1
        fake.poll.return_value = None
        with mock.patch("oeg.capture.CaptureManager._resolve_tcpdump",
                        return_value="/usr/bin/tcpdump"), \
             mock.patch("oeg.capture.subprocess.Popen", return_value=fake) as popen:
            mgr.start("eth0")
        argv = popen.call_args[0][0]
        # argv list, -w not injected as a shell string
        self.assertIsInstance(argv, list)
        self.assertNotIn(";", " ".join(str(a) for a in argv))


class CaptureApiTests(unittest.TestCase):
    def setUp(self):
        from oeg.api import Server
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = Server(('127.0.0.1', 0), Store(self.root), 'secret',
                             capture_dir=str(self.root / "captures"))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.server.capture = CaptureManager(self.root / "captures")

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self._tmp.cleanup()

    def request(self, method, path, body=None, token='secret'):
        conn = HTTPConnection('127.0.0.1', self.server.server_port)
        conn.request(method, '/api/v1/' + path,
                     body=json.dumps(body) if body is not None else None,
                     headers={'Authorization': 'Bearer ' + token})
        resp = conn.getresponse()
        result = (resp.status, json.loads(resp.read()))
        conn.close()
        return result

    def test_capture_status_idle(self):
        st, body = self.request('GET', 'capture')
        self.assertEqual(st, 200)
        self.assertEqual(body['status'], 'idle')
        self.assertIn('captures', body)

    def test_capture_requires_interface(self):
        st, body = self.request('POST', 'capture', {})
        self.assertEqual(st, 400)

    def test_capture_start_requires_tcpdump(self):
        # Force the resolve to fail so the request returns 400 without
        # launching a real capture on the host interface.
        with mock.patch.object(self.server.capture, "_resolve_tcpdump",
                               side_effect=CaptureError("tcpdump not installed")):
            st, body = self.request('POST', 'capture', {'interface': 'eth0'})
        self.assertEqual(st, 400)
        self.assertIn('tcpdump', body.get('error', ''))

    def test_capture_unauth(self):
        st, _ = self.request('GET', 'capture', token='wrong')
        self.assertEqual(st, 401)


if __name__ == "__main__":
    unittest.main()

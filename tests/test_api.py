import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from oeg.api import Server
from oeg.store import Store

class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = Server(('127.0.0.1', 0), Store(Path(self.tmp.name)), 'secret')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config = json.loads((Path(__file__).parent.parent / 'examples/hub.json').read_text())
    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(); self.tmp.cleanup()
    def request(self, method, path, body=None, token='secret'):
        conn = HTTPConnection('127.0.0.1', self.server.server_port)
        conn.request(method, '/api/v1/'+path, body=json.dumps(body) if body is not None else None, headers={'Authorization': 'Bearer '+token})
        response = conn.getresponse(); result = (response.status, json.loads(response.read())); conn.close(); return result
    def test_auth(self):
        self.assertEqual(self.request('GET', 'health', token='wrong')[0], 401)
    def test_commit_and_rollback(self):
        self.assertEqual(self.request('POST', 'candidate', self.config)[0], 200)
        self.assertEqual(self.request('POST', 'commit', {})[1]['revision'], 1)
        self.config['system']['hostname'] = 'second'
        self.assertEqual(self.request('POST', 'candidate', self.config)[0], 200)
        self.assertEqual(self.request('POST', 'commit', {})[1]['revision'], 2)
        self.assertEqual(self.request('POST', 'rollback', {'revision': 1})[1]['revision'], 1)
        active = self.request('GET', 'config')[1]
        self.assertEqual(active['revision'], 1)
        self.assertEqual(active['config']['system']['hostname'], 'oeg-hub')
        self.assertEqual(len(self.request('GET', 'journal')[1]['journal']), 3)
    def test_invalid_candidate(self):
        status, body = self.request('POST', 'candidate', {})
        self.assertEqual(status, 400)
        self.assertIsInstance(body['problems'], list)
        self.assertGreaterEqual(len(body['problems']), 1)
        self.assertEqual(body['error'], '; '.join(body['problems']))
        self.assertIsNone(self.request('GET', 'candidate')[1]['candidate'])

    def test_validate_does_not_stage(self):
        status, body = self.request('POST', 'validate', self.config)
        self.assertEqual(status, 200)
        self.assertTrue(body['valid'])
        self.assertIsInstance(body['warnings'], list)
        self.assertIsNone(self.request('GET', 'candidate')[1]['candidate'])
        bad, rejected = self.request('POST', 'validate', {})
        self.assertEqual(bad, 400)
        self.assertIn('problems', rejected)
        self.assertIsNone(self.request('GET', 'candidate')[1]['candidate'])

    def test_warnings_are_not_persisted(self):
        self.assertEqual(self.request('POST', 'candidate', self.config)[0], 200)
        stored = json.loads((Path(self.tmp.name) / 'candidate.json').read_text())
        self.assertNotIn('_warnings', stored)
        self.assertNotIn('_warnings', self.request('GET', 'candidate')[1]['candidate'])

    def test_ui_assets(self):
        conn = HTTPConnection('127.0.0.1', self.server.server_port)
        for path in ('/model.js', '/form.js', '/app.js'):
            conn.request('GET', path)
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200, path)
            self.assertIn(b'use strict', body)
        conn.request('GET', '/nope.js')
        missing = conn.getresponse()
        missing.read()
        # Static serving is an allowlist checked before auth, so an unknown
        # path falls through to the token check and is 401, not 404.
        self.assertEqual(missing.status, 401)
        conn.close()

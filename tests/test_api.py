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
        self.assertEqual(self.request('POST', 'candidate', {})[0], 400)

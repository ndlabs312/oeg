"""Loopback management API for the revisioned store."""
import argparse
import hmac
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from . import schema
from .configd import apply_config
from .store import Store, StoreError

MAX_BODY = 1024 * 1024

class Server(ThreadingHTTPServer):
    def __init__(self, address, store, token):
        if not token:
            raise ValueError('an API token is required')
        super().__init__(address, Handler)
        self.store, self.token, self.lock = store, token, threading.Lock()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        if self.command == 'GET' and self.path in ('/', '/index.html', '/style.css', '/app.js'):
            name = 'index.html' if self.path == '/' else self.path[1:]
            local = Path(__file__).resolve().parent.parent / 'ui' / name
            installed = Path('/usr/share/oeg/ui') / name
            path = local if local.is_file() else installed
            try:
                data = path.read_bytes()
            except OSError:
                return self.reply(404, {'error': 'not found'})
            self.send_response(200)
            self.send_header('Content-Type', {'html': 'text/html', 'css': 'text/css', 'js': 'text/javascript'}[name.rsplit('.', 1)[1]])
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)
            return
        auth = self.headers.get('Authorization', '')
        expected = 'Bearer ' + self.server.token
        if not hmac.compare_digest(auth.encode(), expected.encode()):
            return self.reply(401, {'error': 'unauthorized'})
        try:
            with self.server.lock:
                store = self.server.store
                if self.command == 'GET':
                    if self.path == '/api/v1/config':
                        rev = store.current()
                        result = {'revision': rev, 'config': store.load(rev) if rev is not None else None}
                    elif self.path == '/api/v1/candidate': result = {'candidate': store.candidate()}
                    elif self.path == '/api/v1/journal': result = {'journal': store.journal()}
                    elif self.path == '/api/v1/health': result = {'status': 'ok'}
                    else: return self.reply(404, {'error': 'not found'})
                else:
                    length = int(self.headers.get('Content-Length', '0'))
                    if length < 0 or length > MAX_BODY: return self.reply(413, {'error': 'body too large'})
                    body = json.loads(self.rfile.read(length)) if length else {}
                    if self.path == '/api/v1/candidate':
                        store.set_candidate(body)
                        result = {'candidate': store.candidate()}
                    elif self.path == '/api/v1/commit':
                        if not isinstance(body, dict) or not isinstance(body.get('note', ''), str): raise ValueError('note must be a string')
                        result = {'revision': store.commit(body.get('note', ''))}
                    elif self.path == '/api/v1/rollback':
                        if not isinstance(body, dict) or (body.get('revision') is not None and (type(body['revision']) is not int or body['revision'] < 1)): raise ValueError('revision must be a positive integer')
                        result = {'revision': store.rollback(body.get('revision'))}
                    else: return self.reply(404, {'error': 'not found'})
                self.reply(200, result)
        except (ValueError, TypeError, StoreError, schema.SchemaError, OSError) as exc:
            self.reply(400, {'error': str(exc)})

    do_GET = dispatch
    do_POST = dispatch


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--listen', default='127.0.0.1')
    p.add_argument('--port', type=int, default=8080)
    p.add_argument('--state', type=Path, default=Path('/var/lib/oeg'))
    p.add_argument('--token-file', type=Path, default=Path('/etc/oeg/api.token'))
    args = p.parse_args(argv)
    mode = args.token_file.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        p.error('token file must be a regular file inaccessible to group and others')
    token = args.token_file.read_text().strip()
    store = Store(args.state, apply=lambda doc, rev: apply_config(doc, rev, args.state))
    Server((args.listen, args.port), store, token).serve_forever()

if __name__ == '__main__': main()

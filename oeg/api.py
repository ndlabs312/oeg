"""Loopback management API for the revisioned store."""
import argparse
import hmac
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from . import schema
from .runtime_apply import apply_revision
from .store import Store, StoreError
from .capture import CaptureManager, CaptureError
from .portal_service import PortalService, cookie_value

MAX_BODY = 1024 * 1024

class Server(ThreadingHTTPServer):
    def __init__(self, address, store, token, capture_dir=None,
                 portal_max_attempts=5, portal_rate_key_mode='source'):
        if not token:
            raise ValueError('an API token is required')
        super().__init__(address, Handler)
        self.store, self.token, self.lock = store, token, threading.Lock()
        # capture_dir defaults to the store root / captures; the caller (main)
        # passes an explicit path when the capture ring should live elsewhere.
        self.capture = CaptureManager(Path(capture_dir) if capture_dir
                                      else Path(getattr(store, 'root', '.') or '.'))
        self.portal = PortalService(store, max_attempts=portal_max_attempts,
                                     rate_key_mode=portal_rate_key_mode)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, obj, headers=None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        if self.command == 'GET' and self.path in ('/', '/index.html', '/style.css', '/app.js', '/model.js', '/form.js'):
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
        portal_path = self.path.split('?', 1)[0]
        if self.command == 'POST' and portal_path == '/api/v1/portal/login':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length < 0 or length > MAX_BODY:
                    return self.reply(413, {'error': 'body too large'})
                body = json.loads(self.rfile.read(length)) if length else {}
                with self.server.lock:
                    status, result, cookie = self.server.portal.login(
                        body, source=self.client_address[0])
                headers = {'Set-Cookie': cookie} if cookie else {}
                if isinstance(result.get('retry_after'), int):
                    headers['Retry-After'] = str(result['retry_after'])
                return self.reply(status, result, headers)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                return self.reply(400, {'status': 'error', 'error': 'invalid JSON or request body'})
        if self.command == 'POST' and portal_path == '/api/v1/portal/logout':
            with self.server.lock:
                status, result, cookie = self.server.portal.logout(
                    cookie_value(self.headers.get('Cookie')))
            return self.reply(status, result, {'Set-Cookie': cookie})
        if self.command == 'GET' and portal_path == '/api/v1/portal/session':
            with self.server.lock:
                status, result = self.server.portal.session_response(
                    cookie_value(self.headers.get('Cookie')))
            return self.reply(status, result)
        if self.command == 'GET' and portal_path == '/api/v1/portal/policy':
            query = self.path.split('?', 1)[1] if '?' in self.path else ''
            destination = parse_qs(query).get('next', [''])[0]
            with self.server.lock:
                status, result = self.server.portal.policy_response(
                    destination, cookie_value(self.headers.get('Cookie')))
            return self.reply(status, result)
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
                    elif self.path == '/api/v1/capture':
                        st = self.server.capture.status()
                        result = {'status': 'running' if st.running else 'idle',
                                  'pid': st.pid, 'path': st.path,
                                  'captures': self.server.capture.list_captures()}
                    else: return self.reply(404, {'error': 'not found'})
                else:
                    length = int(self.headers.get('Content-Length', '0'))
                    if length < 0 or length > MAX_BODY: return self.reply(413, {'error': 'body too large'})
                    body = json.loads(self.rfile.read(length)) if length else {}
                    if self.path == '/api/v1/candidate':
                        store.set_candidate(body)
                        result = {'candidate': store.candidate()}
                    elif self.path == '/api/v1/validate':
                        # Check without staging. validate() annotates its input,
                        # so it runs on a copy and the caller's body is unchanged.
                        if not isinstance(body, dict):
                            raise ValueError('document must be an object')
                        checked = schema.validate(json.loads(json.dumps(body)))
                        result = {'valid': True, 'warnings': list(checked.get('_warnings') or [])}
                    elif self.path == '/api/v1/commit':
                        if not isinstance(body, dict) or not isinstance(body.get('note', ''), str): raise ValueError('note must be a string')
                        revision = store.commit(body.get('note', ''))
                        result = {'revision': revision,
                                  'applied': bool(isinstance(store.last_runtime_result, dict) and
                                                  store.last_runtime_result.get('ok') is True),
                                  'apply': store.last_runtime_result}
                    elif self.path == '/api/v1/rollback':
                        if not isinstance(body, dict) or (body.get('revision') is not None and (type(body['revision']) is not int or body['revision'] < 1)): raise ValueError('revision must be a positive integer')
                        revision = store.rollback(body.get('revision'))
                        result = {'revision': revision,
                                  'applied': bool(isinstance(store.last_runtime_result, dict) and
                                                  store.last_runtime_result.get('ok') is True),
                                  'apply': store.last_runtime_result}
                    elif self.path == '/api/v1/capture':
                        if not isinstance(body, dict) or not isinstance(body.get('interface', ''), str) or not body.get('interface'):
                            raise ValueError('capture requires an "interface" string')
                        f = body.get('filter')
                        if f is not None and not isinstance(f, str):
                            raise ValueError('capture "filter" must be a string')
                        st = self.server.capture.start(body['interface'], f)
                        result = {'status': 'running', 'pid': st.pid, 'path': st.path}
                    elif self.path == '/api/v1/capture/stop':
                        st = self.server.capture.stop()
                        result = {'status': 'idle' if not st.running else 'running'}
                    else: return self.reply(404, {'error': 'not found'})
                self.reply(200, result)
        except (ValueError, TypeError, StoreError, schema.SchemaError, OSError, CaptureError) as exc:
            payload = {'error': str(exc)}
            problems = getattr(exc, 'problems', None)
            if isinstance(problems, list):
                payload['problems'] = [str(item) for item in problems]
            self.reply(400, payload)

    do_GET = dispatch
    do_POST = dispatch


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--listen', default='127.0.0.1')
    p.add_argument('--port', type=int, default=8080)
    p.add_argument('--state', type=Path, default=Path('/var/lib/oeg'))
    p.add_argument('--token-file', type=Path, default=Path('/etc/oeg/api.token'))
    p.add_argument('--runtime-socket', type=Path,
                   default=Path('/run/oeg-runtime/apply.sock'))
    args = p.parse_args(argv)
    mode = args.token_file.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        p.error('token file must be a regular file inaccessible to group and others')
    token = args.token_file.read_text().strip()
    store = Store(args.state, runtime_apply=lambda doc, rev, previous:
                  apply_revision(rev, previous, args.runtime_socket))
    Server((args.listen, args.port), store, token).serve_forever()

if __name__ == '__main__': main()

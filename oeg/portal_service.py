"""Session and policy service around the RADIUS-backed portal login.

The service deliberately contains no HTML and no firewall commands. It owns
the stateful part of the portal contract: a short-lived HMAC-signed session,
the walled-garden decision, and small HTTP adapters used by the management API
and the dedicated loopback listener.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import portal as login_portal
from .configd import apply_config
from .store import Store, StoreError

COOKIE_NAME = "oeg_session"
DEFAULT_PORT = 8081
DEFAULT_REDIRECT = "http://127.0.0.1:8081/"
MAX_PORTAL_BODY = 64 * 1024


class PortalServiceError(RuntimeError):
    """The portal is unavailable or its committed configuration is invalid."""


class SessionError(PortalServiceError):
    """A supplied portal session token is absent, malformed, or expired."""


@dataclass
class _AttemptState:
    failures: int = 0
    blocked_until: float = 0.0


class RateLimiter:
    """Ephemeral exponential backoff for failed portal logins.

    ``key_mode='source'`` makes one client address share a bucket. The
    ``source_user`` mode is useful when separate identities behind one source
    should not lock one another out. The object is independently safe for
    callers outside the HTTP server; the API additionally serializes portal
    operations with its existing server lock.
    """

    def __init__(self, max_attempts: int = 5, base_backoff: float = 1.0,
                 max_backoff: float = 60.0, key_mode: str = "source"):
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if base_backoff <= 0 or max_backoff < base_backoff:
            raise ValueError("backoff values must be positive and ordered")
        if key_mode not in ("source", "source_user"):
            raise ValueError("key_mode must be source or source_user")
        self.max_attempts = max_attempts
        self.base_backoff = float(base_backoff)
        self.max_backoff = float(max_backoff)
        self.key_mode = key_mode
        self._states: dict[tuple[str, str], _AttemptState] = {}
        self._lock = threading.RLock()

    def _key(self, source: str, username: str) -> tuple[str, str]:
        source = source if isinstance(source, str) and source else "unknown"
        return (source, username if self.key_mode == "source_user" else "")

    def retry_after(self, source: str, username: str, now: float | None = None) -> int:
        current = time.time() if now is None else now
        key = self._key(source, username)
        with self._lock:
            state = self._states.get(key)
            if state is None or state.blocked_until <= current:
                return 0
            return max(1, int(state.blocked_until - current + 0.999999))

    def record_failure(self, source: str, username: str, now: float | None = None) -> int:
        current = time.time() if now is None else now
        key = self._key(source, username)
        with self._lock:
            state = self._states.setdefault(key, _AttemptState())
            state.failures += 1
            if state.failures < self.max_attempts:
                return 0
            exponent = state.failures - self.max_attempts
            delay = min(self.max_backoff, self.base_backoff * (2 ** exponent))
            state.blocked_until = current + delay
            return max(1, int(delay))

    def record_success(self, source: str, username: str) -> None:
        with self._lock:
            self._states.pop(self._key(source, username), None)

    def clear(self) -> None:
        with self._lock:
            self._states.clear()


@dataclass(frozen=True)
class PortalSession:
    username: str
    expires_at: int


class SessionSigner:
    """Issue and verify compact, signed portal session tokens."""

    def __init__(self, secret_path: Path, ttl: int = 3600):
        self.secret_path = Path(secret_path)
        self.ttl = ttl
        self.secret = self._read_or_create_secret()

    def _read_or_create_secret(self) -> bytes:
        path = self.secret_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PortalServiceError(f"cannot create session secret directory: {exc}") from exc
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        except OSError as exc:
            raise PortalServiceError(f"cannot create portal session secret: {exc}") from exc
        else:
            try:
                os.write(fd, secrets.token_bytes(32))
            finally:
                os.close(fd)
        try:
            mode = path.stat()
            if not stat.S_ISREG(mode.st_mode) or mode.st_mode & 0o077:
                raise PortalServiceError("portal session secret must be a private regular file")
            secret = path.read_bytes()
        except OSError as exc:
            raise PortalServiceError(f"cannot read portal session secret: {exc}") from exc
        if len(secret) < 32:
            raise PortalServiceError("portal session secret is too short")
        return secret

    @staticmethod
    def _encode_username(username: str) -> str:
        return base64.urlsafe_b64encode(username.encode("utf-8")).rstrip(b"=").decode("ascii")

    @staticmethod
    def _decode_username(encoded: str) -> str:
        if not encoded or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in encoded):
            raise SessionError("malformed portal session")
        try:
            raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            username = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise SessionError("malformed portal session") from exc
        if not username or len(username) > 256:
            raise SessionError("malformed portal session")
        return username

    def _mac(self, username: str, expires_at: int, nonce: str) -> str:
        # The delimiter makes the signed fields unambiguous. The nonce gives
        # each login a distinct token while the signed core remains tied to
        # the username and expiry.
        message = (username.encode("utf-8") + b":" + str(expires_at).encode("ascii")
                   + b":" + nonce.encode("ascii"))
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()

    def issue(self, username: str, now: float | None = None) -> tuple[str, int]:
        if not isinstance(username, str) or not username or len(username) > 256:
            raise PortalServiceError("username is invalid")
        expires_at = int(time.time() if now is None else now) + self.ttl
        nonce = secrets.token_urlsafe(18)
        token = f"{self._encode_username(username)}.{expires_at}.{nonce}.{self._mac(username, expires_at, nonce)}"
        return token, expires_at

    def verify(self, token: str, now: float | None = None) -> PortalSession:
        if not isinstance(token, str):
            raise SessionError("portal session is required")
        parts = token.split(".")
        if len(parts) != 4:
            raise SessionError("malformed portal session")
        username = self._decode_username(parts[0])
        try:
            expires_at = int(parts[1])
        except ValueError as exc:
            raise SessionError("malformed portal session") from exc
        nonce = parts[2]
        if not nonce or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in nonce):
            raise SessionError("malformed portal session")
        supplied = parts[3]
        if len(supplied) != hashlib.sha256().digest_size * 2:
            raise SessionError("malformed portal session")
        try:
            expected = self._mac(username, expires_at, nonce)
            valid = hmac.compare_digest(supplied, expected)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise SessionError("invalid portal session")
        if expires_at <= int(time.time() if now is None else now):
            raise SessionError("portal session expired")
        return PortalSession(username, expires_at)


class SessionRegistry:
    """Stateful single-active-session and revocation layer for a signer."""

    def __init__(self, signer: SessionSigner):
        self.signer = signer
        self._active: dict[str, PortalSession] = {}
        self._by_user: dict[str, set[str]] = {}
        self._lock = threading.RLock()

    def _cleanup(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        expired = [token for token, session in self._active.items()
                   if session.expires_at <= current]
        for token in expired:
            session = self._active.pop(token)
            tokens = self._by_user.get(session.username)
            if tokens is not None:
                tokens.discard(token)
                if not tokens:
                    self._by_user.pop(session.username, None)

    def issue(self, username: str, now: float | None = None) -> tuple[str, int]:
        with self._lock:
            self._cleanup(now)
            for old_token in self._by_user.pop(username, set()):
                self._active.pop(old_token, None)
            token, expires_at = self.signer.issue(username, now)
            self._active[token] = PortalSession(username, expires_at)
            self._by_user.setdefault(username, set()).add(token)
            return token, expires_at

    def verify(self, token: str | None, now: float | None = None) -> PortalSession:
        session = self.signer.verify(token or "", now)
        with self._lock:
            self._cleanup(now)
            active = self._active.get(token or "")
            if active is None:
                raise SessionError("portal session revoked or unknown")
            return active

    def revoke(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            session = self._active.pop(token, None)
            if session is None:
                return False
            tokens = self._by_user.get(session.username)
            if tokens is not None:
                tokens.discard(token)
                if not tokens:
                    self._by_user.pop(session.username, None)
            return True

    def invalidate_user(self, username: str) -> int:
        with self._lock:
            tokens = self._by_user.pop(username, set())
            for token in tokens:
                self._active.pop(token, None)
            return len(tokens)


@dataclass(frozen=True)
class PortalPolicy:
    enabled: bool
    redirect_url: str
    walled_garden: tuple[str, ...]
    session_ttl: int
    session_secret_file: str | None

    @classmethod
    def from_auth(cls, auth: dict) -> "PortalPolicy":
        cfg = (auth or {}).get("portal") or {}
        if not isinstance(cfg, dict):
            raise PortalServiceError("auth.portal must be an object")
        return cls(
            enabled=cfg.get("enabled", True),
            redirect_url=cfg.get("redirect_url", DEFAULT_REDIRECT),
            walled_garden=tuple(cfg.get("walled_garden") or ()),
            session_ttl=cfg.get("session_ttl", 3600),
            session_secret_file=cfg.get("session_secret_file"),
        )

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "redirect_url": self.redirect_url,
            "walled_garden": list(self.walled_garden),
            "session_ttl": self.session_ttl,
        }

    @staticmethod
    def _host_matches(host: str, entry: str) -> bool:
        host = host.rstrip(".").lower()
        entry = entry.rstrip(".").lower()
        try:
            address = ipaddress.ip_address(host)
            return address in ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return host == entry or host.endswith("." + entry)

    def is_walled_garden(self, destination: str) -> bool:
        if not isinstance(destination, str):
            return False
        try:
            parsed = urlsplit(destination)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            host = parsed.hostname
        except ValueError:
            return False
        return any(self._host_matches(host, entry) for entry in self.walled_garden)

    def redirect_for(self, destination: str) -> str:
        if not isinstance(destination, str):
            return self.redirect_url
        try:
            parsed = urlsplit(destination)
            safe_next = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        except ValueError:
            safe_next = False
        if not safe_next:
            return self.redirect_url
        separator = "&" if "?" in self.redirect_url else "?"
        return self.redirect_url + separator + "next=" + quote(destination, safe="")

    def decide(self, destination: str, authenticated: bool) -> dict:
        if authenticated:
            return {"action": "allow", "reason": "authenticated"}
        if self.is_walled_garden(destination):
            return {"action": "allow", "reason": "walled-garden"}
        return {
            "action": "redirect",
            "reason": "authentication-required",
            "location": self.redirect_for(destination),
        }


def cookie_value(header: str | None) -> str | None:
    """Extract only the portal cookie from a Cookie header."""
    if not header:
        return None
    for item in header.split(";"):
        name, separator, value = item.strip().partition("=")
        if separator and name == COOKIE_NAME:
            return value
    return None


class PortalService:
    """Shared portal operations used by both HTTP surfaces."""

    def __init__(self, store: Store, max_attempts: int = 5,
                 base_backoff: float = 1.0, max_backoff: float = 60.0,
                 rate_key_mode: str = "source"):
        self.store = store
        self.state_root = Path(getattr(store, "root", "."))
        self._lock = threading.RLock()
        self.rate_limiter = RateLimiter(
            max_attempts=max_attempts,
            base_backoff=base_backoff,
            max_backoff=max_backoff,
            key_mode=rate_key_mode,
        )
        self._sessions: dict[tuple[Path, int], SessionRegistry] = {}

    def _auth(self) -> dict:
        try:
            rev = self.store.current()
            if rev is None:
                raise PortalServiceError("no committed portal configuration")
            doc = self.store.load(rev)
        except StoreError as exc:
            raise PortalServiceError(str(exc)) from exc
        auth = doc.get("auth") or {}
        if not isinstance(auth, dict) or not auth.get("portal"):
            raise PortalServiceError("portal is not configured")
        return auth

    def _policy(self, auth: dict | None = None) -> PortalPolicy:
        policy = PortalPolicy.from_auth(self._auth() if auth is None else auth)
        if not policy.enabled:
            raise PortalServiceError("portal is disabled")
        return policy

    def _session_registry(self, policy: PortalPolicy) -> SessionRegistry:
        path = (Path(policy.session_secret_file) if policy.session_secret_file
                else self.state_root / "portal.session.key")
        key = (path, policy.session_ttl)
        with self._lock:
            registry = self._sessions.get(key)
            if registry is None:
                registry = SessionRegistry(SessionSigner(path, policy.session_ttl))
                self._sessions[key] = registry
            return registry

    @staticmethod
    def _validate_login_payload(payload: object) -> tuple[str, str]:
        if not isinstance(payload, dict):
            raise ValueError("login body must be an object")
        username = payload.get("username")
        password = payload.get("password")
        if not isinstance(username, str) or not username or len(username) > 256:
            raise ValueError("username required")
        if not isinstance(password, str) or not password or len(password) > 4096:
            raise ValueError("password required")
        return username, password

    def login(self, payload: object, source: str = "unknown") -> tuple[int, dict, str | None]:
        try:
            username, password = self._validate_login_payload(payload)
            with self._lock:
                retry_after = self.rate_limiter.retry_after(source, username)
                if retry_after:
                    return 429, {
                        "status": "error",
                        "error": "too many login attempts",
                        "retry_after": retry_after,
                    }, None
                auth = self._auth()
                policy = self._policy(auth)
                result = login_portal.handle_login(
                    auth, json.dumps({"username": username, "password": password})
                )
                if result.get("status") == "reject":
                    retry_after = self.rate_limiter.record_failure(source, username)
                    response = {"status": "reject", "username": username}
                    if retry_after:
                        response["retry_after"] = retry_after
                    return 401, response, None
                if result.get("status") == "accept":
                    self.rate_limiter.record_success(source, username)
        except (ValueError, PortalServiceError) as exc:
            return 400, {"status": "error", "error": str(exc)}, None
        if result.get("status") != "accept":
            error = result.get("error", "portal authentication failed")
            status = 503 if str(error).startswith("radius timeout:") else 400
            return status, {"status": "error", "error": error}, None
        try:
            token, expires_at = self._session_registry(policy).issue(username)
        except PortalServiceError as exc:
            return 503, {"status": "error", "error": str(exc)}, None
        cookie = (
            f"{COOKIE_NAME}={token}; Max-Age={policy.session_ttl}; Path=/; "
            "HttpOnly; SameSite=Lax"
        )
        return 200, {
            "status": "accept",
            "username": username,
            "session_token": token,
            "expires_at": expires_at,
        }, cookie

    def authenticate_session(self, token: str | None) -> PortalSession:
        policy = self._policy()
        return self._session_registry(policy).verify(token or "")

    def session_response(self, token: str | None) -> tuple[int, dict]:
        try:
            session = self.authenticate_session(token)
        except (PortalServiceError, SessionError) as exc:
            return 401, {"authenticated": False, "error": str(exc)}
        return 200, {
            "authenticated": True,
            "username": session.username,
            "expires_at": session.expires_at,
        }

    def logout(self, token: str | None) -> tuple[int, dict, str]:
        revoked = False
        try:
            policy = self._policy()
            revoked = self._session_registry(policy).revoke(token)
        except PortalServiceError:
            # Logout is idempotent and must still clear a stale browser cookie
            # when the committed portal configuration is unavailable.
            pass
        cookie = f"{COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
        return 200, {"status": "logged_out", "revoked": revoked}, cookie

    def invalidate_user(self, username: str) -> int:
        """Revoke every active session for ``username``."""
        with self._lock:
            policy = self._policy()
            return self._session_registry(policy).invalidate_user(username)

    def policy_response(self, destination: str, token: str | None) -> tuple[int, dict]:
        try:
            policy = self._policy()
            authenticated = False
            if token:
                try:
                    self._session_registry(policy).verify(token)
                    authenticated = True
                except SessionError:
                    pass
            return 200, policy.decide(destination, authenticated)
        except PortalServiceError as exc:
            return 400, {"error": str(exc)}


class PortalServer(ThreadingHTTPServer):
    def __init__(self, address, store: Store):
        self.store = store
        self.lock = threading.Lock()
        self.portal = PortalService(store)
        super().__init__(address, PortalHandler)


class PortalHandler(BaseHTTPRequestHandler):
    server: PortalServer

    def log_message(self, format, *args):
        pass

    def reply(self, status: int, payload: dict, headers: dict[str, str] | None = None):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> object:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > MAX_PORTAL_BODY:
            raise ValueError("portal request body too large")
        try:
            return json.loads(self.rfile.read(length)) if length else {}
        except json.JSONDecodeError as exc:
            raise ValueError("invalid JSON") from exc

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/v1/portal/logout":
            return self._logout()
        if path != "/api/v1/portal/login":
            return self.reply(404, {"error": "not found"})
        try:
            body = self._body()
            with self.server.lock:
                status, payload, cookie = self.server.portal.login(
                    body, source=self.client_address[0])
        except ValueError as exc:
            return self.reply(400, {"status": "error", "error": str(exc)})
        headers = {"Set-Cookie": cookie} if cookie else {}
        if isinstance(payload.get("retry_after"), int):
            headers["Retry-After"] = str(payload["retry_after"])
        return self.reply(status, payload, headers)

    def _logout(self):
        with self.server.lock:
            status, payload, cookie = self.server.portal.logout(
                cookie_value(self.headers.get("Cookie")))
        return self.reply(status, payload, {"Set-Cookie": cookie})

    def do_GET(self):
        path = urlsplit(self.path).path
        token = cookie_value(self.headers.get("Cookie"))
        if path == "/api/v1/portal/session":
            with self.server.lock:
                status, payload = self.server.portal.session_response(token)
            return self.reply(status, payload)
        if path == "/api/v1/portal/policy":
            values = parse_qs(urlsplit(self.path).query)
            destination = values.get("next", [""])[0]
            with self.server.lock:
                status, payload = self.server.portal.policy_response(destination, token)
            return self.reply(status, payload)
        return self.reply(404, {"error": "not found"})


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--listen", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--state", type=Path, default=Path("/var/lib/oeg"))
    args = p.parse_args(argv)
    if args.listen != "127.0.0.1":
        p.error("portal service is loopback-only")
    store = Store(args.state, apply=lambda doc, rev: apply_config(doc, rev, args.state))
    PortalServer((args.listen, args.port), store).serve_forever()


if __name__ == "__main__":
    main()

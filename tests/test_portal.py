"""Tests for oeg.portal — the RADIUS-backed captive portal login (Tier 3 item 3.1).

Secret handling and misconfiguration paths are tested without a server; the
authenticate() round-trip is tested against the fake RADIUS server from
tests.test_radius.

Run: python3 -m unittest tests.test_portal
"""
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from oeg import portal, radius, schema
from oeg.api import Server
from oeg.portal_service import PortalPolicy, RateLimiter, SessionError, SessionSigner
from oeg.store import Store
from tests.test_radius import FakeRadiusServer


def _auth_doc(**overrides):
    doc = {
        "system": {"hostname": "oeg"},
        "interfaces": [],
        "auth": {"radius": {"host": "127.0.0.1", "port": 1812,
                            "secret": "s3cret"}},
    }
    for k, v in overrides.items():
        doc["auth"]["radius"][k] = v
    return doc


class SecretResolutionTests(unittest.TestCase):
    def test_inline_secret(self):
        auth = {"radius": {"secret": "topsecret"}}
        self.assertEqual(portal.resolve_secret(auth), "topsecret")

    def test_secret_file_preferred(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "secret"
            p.write_text("from-file\n")
            p.chmod(0o600)
            auth = {"radius": {"secret": "inline", "secret_file": str(p)}}
            self.assertEqual(portal.resolve_secret(auth), "from-file")

    def test_missing_secret_raises(self):
        with self.assertRaises(portal.PortalError):
            portal.resolve_secret({"radius": {"host": "1.2.3.4"}})

    def test_world_readable_secret_file_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "secret"
            p.write_text("x\n")
            p.chmod(0o644)
            auth = {"radius": {"secret_file": str(p)}}
            with self.assertRaises(portal.PortalError):
                portal.resolve_secret(auth)


class SchemaAuthTests(unittest.TestCase):
    def test_auth_radius_valid(self):
        schema.validate(_auth_doc())

    def test_auth_requires_host(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "auth": {"radius": {"secret": "x"}}}
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("host" in p for p in ctx.exception.problems))

    def test_secret_and_secret_file_mutually_exclusive(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "auth": {"radius": {"host": "1.2.3.4", "secret": "x",
                                   "secret_file": "/etc/oeg/radius.secret"}}}
        with self.assertRaises(schema.SchemaError) as ctx:
            schema.validate(doc)
        self.assertTrue(any("not both" in p for p in ctx.exception.problems))

    def test_portal_listen_only_loopback(self):
        doc = {"system": {"hostname": "oeg"}, "interfaces": [],
               "auth": {"portal": {"listen": "0.0.0.0"}}}
        with self.assertRaises(schema.SchemaError):
            schema.validate(doc)


class HandleLoginTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeRadiusServer("s3cret", {"alice": True}, reply_attrs=[(18, b"hi")]).start()
        self.auth = {"radius": {"host": "127.0.0.1", "port": self.server.port,
                                 "secret": "s3cret"}}

    def tearDown(self):
        self.server.stop()

    def test_accept(self):
        result = portal.handle_login(self.auth, '{"username": "alice", "password": "pw"}')
        self.assertEqual(result["status"], "accept")
        self.assertEqual(result["reply"], "hi")

    def test_reject(self):
        result = portal.handle_login(self.auth, '{"username": "bob", "password": "pw"}')
        self.assertEqual(result["status"], "reject")

    def test_malformed_json(self):
        result = portal.handle_login(self.auth, "not json")
        self.assertEqual(result["status"], "error")

    def test_missing_fields(self):
        self.assertEqual(portal.handle_login(self.auth, '{"username": "x"}')["status"], "error")


class SessionSignerTests(unittest.TestCase):
    def test_issue_verify_and_key_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "session.key"
            signer = SessionSigner(path, ttl=60)
            token, expires = signer.issue("alice", now=1000)
            session = signer.verify(token, now=1001)
            self.assertEqual(session.username, "alice")
            self.assertEqual(session.expires_at, expires)
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertEqual(SessionSigner(path, ttl=60).verify(token, now=1001), session)

    def test_tampering_and_expiry_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            signer = SessionSigner(Path(d) / "session.key", ttl=60)
            token, _ = signer.issue("alice", now=1000)
            parts = token.split(".")
            parts[0] = signer._encode_username("mallory")
            with self.assertRaises(SessionError):
                signer.verify(".".join(parts), now=1001)
            with self.assertRaises(SessionError):
                signer.verify(token, now=1060)

    def test_group_readable_key_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "session.key"
            path.write_bytes(b"x" * 32)
            path.chmod(0o640)
            with self.assertRaises(Exception):
                SessionSigner(path)


class WalledGardenTests(unittest.TestCase):
    def setUp(self):
        self.policy = PortalPolicy(
            enabled=True,
            redirect_url="http://127.0.0.1:8081/login",
            walled_garden=("example.com", "192.0.2.0/24"),
            session_ttl=3600,
            session_secret_file=None,
        )

    def test_host_and_cidr_allowlist(self):
        self.assertTrue(self.policy.is_walled_garden("https://example.com/terms"))
        self.assertTrue(self.policy.is_walled_garden("https://cdn.example.com/file"))
        self.assertTrue(self.policy.is_walled_garden("http://192.0.2.18/"))
        self.assertFalse(self.policy.is_walled_garden("https://evil.example.net/"))

    def test_redirect_and_authenticated_decisions(self):
        decision = self.policy.decide("https://outside.example/", authenticated=False)
        self.assertEqual(decision["action"], "redirect")
        self.assertIn("next=https%3A%2F%2Foutside.example%2F", decision["location"])
        self.assertEqual(self.policy.decide("https://outside.example/", True)["action"], "allow")
        self.assertEqual(self.policy.decide("https://example.com/", False)["reason"], "walled-garden")


class RateLimiterTests(unittest.TestCase):
    def test_lockout_and_exponential_backoff(self):
        limiter = RateLimiter(max_attempts=2, base_backoff=5, max_backoff=20)
        self.assertEqual(limiter.record_failure("198.51.100.10", "alice", now=100), 0)
        self.assertEqual(limiter.record_failure("198.51.100.10", "alice", now=100), 5)
        self.assertGreater(limiter.retry_after("198.51.100.10", "alice", now=101), 0)
        self.assertEqual(limiter.retry_after("198.51.100.10", "alice", now=105), 0)
        self.assertEqual(limiter.record_failure("198.51.100.10", "alice", now=105), 10)

    def test_source_and_source_user_keying(self):
        by_source = RateLimiter(max_attempts=1, base_backoff=5)
        by_source.record_failure("198.51.100.10", "alice", now=100)
        self.assertGreater(by_source.retry_after("198.51.100.10", "bob", now=100), 0)

        by_user = RateLimiter(max_attempts=1, base_backoff=5, key_mode="source_user")
        by_user.record_failure("198.51.100.10", "alice", now=100)
        self.assertEqual(by_user.retry_after("198.51.100.10", "bob", now=100), 0)
        self.assertGreater(by_user.retry_after("198.51.100.10", "alice", now=100), 0)

    def test_success_clears_bucket(self):
        limiter = RateLimiter(max_attempts=1, base_backoff=5)
        limiter.record_failure("198.51.100.10", "alice", now=100)
        limiter.record_success("198.51.100.10", "alice")
        self.assertEqual(limiter.retry_after("198.51.100.10", "alice", now=100), 0)


class PortalApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.radius_server = FakeRadiusServer("s3cret", {"alice": True}).start()
        self.store = Store(Path(self.tmp.name))
        self.store.commit_document({
            "system": {"hostname": "oeg"},
            "interfaces": [],
            "auth": {
                "radius": {"host": "127.0.0.1", "port": self.radius_server.port,
                            "secret": "s3cret"},
                "portal": {
                    "listen": "127.0.0.1",
                    "port": 8081,
                    "redirect_url": "http://127.0.0.1:8081/login",
                    "walled_garden": ["example.com", "192.0.2.0/24"],
                    "session_ttl": 3600,
                },
            },
        })
        self.server = Server(("127.0.0.1", 0), self.store, "management-token",
                             portal_max_attempts=2)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.radius_server.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port)
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        conn.request(method, path,
                     body=json.dumps(body) if body is not None else None,
                     headers=request_headers)
        response = conn.getresponse()
        result = json.loads(response.read())
        values = {key: value for key, value in response.getheaders()}
        conn.close()
        return response.status, result, values

    def test_login_is_public_and_sets_cookie(self):
        status, body, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "accept")
        self.assertIn("session_token", body)
        self.assertIn("oeg_session=", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_session_endpoint_validates_cookie(self):
        status, body, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/v1/portal/session")[0], 401)
        status, body, _ = self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["username"], "alice")
        tampered = cookie[:-1] + ("0" if cookie[-1] != "0" else "1")
        self.assertEqual(self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": tampered}
        )[0], 401)

    def test_new_login_replaces_previous_single_session(self):
        first = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        second = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        first_cookie = first[2]["Set-Cookie"].split(";", 1)[0]
        second_cookie = second[2]["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": first_cookie}
        )[0], 401)
        self.assertEqual(self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": second_cookie}
        )[0], 200)

    def test_logout_revokes_cookie_and_clears_browser_state(self):
        _, _, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, body, logout_headers = self.request(
            "POST", "/api/v1/portal/logout", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["revoked"])
        self.assertIn("Max-Age=0", logout_headers["Set-Cookie"])
        self.assertEqual(self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": cookie}
        )[0], 401)

    def test_invalidate_user_revokes_active_session(self):
        _, _, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.server.portal.invalidate_user("alice"), 1)
        self.assertEqual(self.request(
            "GET", "/api/v1/portal/session", headers={"Cookie": cookie}
        )[0], 401)

    def test_rate_limit_blocks_source_then_allows_after_backoff(self):
        for _ in range(2):
            status, _, _ = self.request(
                "POST", "/api/v1/portal/login",
                {"username": "unknown", "password": "pw"},
            )
            self.assertEqual(status, 401)
        status, body, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        self.assertEqual(status, 429)
        self.assertEqual(body["error"], "too many login attempts")
        self.assertIn("Retry-After", headers)
        time.sleep(1.05)
        status, body, _ = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "alice", "password": "pw"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "accept")

    def test_policy_route_exposes_enforcement_decision(self):
        status, body, _ = self.request(
            "GET", "/api/v1/portal/policy?next=https%3A%2F%2Foutside.example%2F"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "redirect")
        self.assertIn("authentication-required", body["reason"])
        status, body, _ = self.request(
            "GET", "/api/v1/portal/policy?next=https%3A%2F%2Fexample.com%2F"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "allow")

    def test_reject_does_not_issue_session(self):
        status, body, headers = self.request(
            "POST", "/api/v1/portal/login",
            {"username": "unknown", "password": "pw"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["status"], "reject")
        self.assertNotIn("Set-Cookie", headers)


class PortalUnitTests(unittest.TestCase):
    def test_systemd_unit_is_loopback_only_and_hardened(self):
        unit = (Path(__file__).parent.parent /
                "image/overlay/etc/systemd/system/oeg-portal.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 -m oeg.portal_service --listen 127.0.0.1", unit)
        self.assertIn("User=oeg", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("ReadWritePaths=/var/lib/oeg", unit)


if __name__ == "__main__":
    unittest.main()

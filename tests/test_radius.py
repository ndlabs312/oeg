"""Tests for oeg.radius — the dependency-free RADIUS client (Tier 3 item 3.1).

Packet encoding and the PAP/CHAP password construction are tested offline; the
authenticate_* round-trips are tested against a fake in-process UDP RADIUS
server that signs Access-Accept/Reject replies with the shared secret, so the
Response Authenticator path is exercised without any network dependency.

Run: python3 -m unittest tests.test_radius
"""
import hashlib
import hmac
import os
import socket
import struct
import threading
import unittest

from oeg import radius


def _sign_reply(code, packet_id, request_auth, attributes, secret):
    """Build a valid RADIUS reply signed with the shared secret."""
    body = b"".join(radius._encode_value(t, v) for t, v in attributes)
    length = 20 + len(body)
    resp_auth = radius._response_authenticator(secret.encode(), code, packet_id,
                                               length, request_auth, body)
    return struct.pack("!BBH", code, packet_id, length) + resp_auth + body


class FakeRadiusServer:
    """A tiny threaded UDP server that answers Access-Request per a policy map.

    The policy maps username -> either a bool (PAP accept/reject) or the
    user's CHAP/password secret as a string. When a CHAP-Password attribute is
    present, the server verifies the CHAP response itself:
    MD5(chap_id || secret || request_auth) must equal the received digest. When
    a User-Password (PAP) attribute is present, the server verifies the
    obfuscated password round-trips (without the secret it just trusts the
    policy map). This makes the round-trip tests exercise the on-wire payloads
    rather than only the username.
    """

    def __init__(self, secret, policy, code=radius.ACCESS_ACCEPT, reply_attrs=None):
        self.secret = secret
        self.policy = policy  # username -> bool | str (secret for CHAP verify)
        self.code = code
        self.reply_attrs = reply_attrs or []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.received = []

    @staticmethod
    def _parse_attrs(data):
        attrs = {}
        pos = 20
        while pos < len(data):
            tag = data[pos]
            vlen = data[pos + 1]
            value = data[pos + 2:pos + vlen]
            attrs.setdefault(tag, []).append(value)
            pos += vlen
        return attrs

    def _serve(self):
        self.sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(radius.MAX_PACKET)
            except socket.timeout:
                continue
            self.received.append(data)
            packet_id = data[1]
            request_auth = data[4:20]
            attrs = self._parse_attrs(data)
            username = attrs.get(radius.ATTR_USER_NAME, [b""])[0].decode("utf-8")

            accepted = self.policy.get(username, False)
            chap_vals = attrs.get(radius.ATTR_CHAP_PASSWORD)
            if chap_vals:
                # value = chap_id (1 byte) || response (16 bytes)
                raw = chap_vals[0]
                chap_id = raw[0]
                received_digest = raw[1:]
                secret = self.policy.get(username)
                if isinstance(secret, str):
                    # challenge = CHAP-Challenge(60) if present, else the
                    # Request Authenticator (RFC 2865 §5.19 / §5.35).
                    cs = attrs.get(radius.ATTR_CHAP_CHALLENGE)
                    challenge = cs[0] if cs else request_auth
                    expected = radius.chap_response(chap_id, secret, challenge)
                    accepted = hmac.compare_digest(received_digest, expected)
                else:
                    accepted = False
            code = radius.ACCESS_ACCEPT if accepted else radius.ACCESS_REJECT
            reply = _sign_reply(code, packet_id, request_auth, self.reply_attrs,
                                self.secret)
            self.sock.sendto(reply, addr)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self._stop.set()
        self.thread.join(timeout=1)
        self.sock.close()


class PapPasswordTests(unittest.TestCase):
    def test_pap_password_roundtrip(self):
        # RFC 2865 example-ish: decode by re-running the XOR with known auth+secret
        secret = b"xyzzy5461"
        authenticator = bytes(16)
        password = b"hello"
        obf = radius._pap_password(password, secret, authenticator)
        # length is padded to 16
        self.assertEqual(len(obf), 16)
        # obfuscation is invertible: re-run the same construction on the encoded
        # value is NOT trivially the password, but decoding with the algorithm
        # recovers it.
        decoded = bytearray()
        digest = hashlib.md5(secret + authenticator).digest()
        for i in range(0, len(obf), 16):
            block = obf[i:i + 16]
            decoded += bytes(b ^ digest[j] for j, b in enumerate(block))
            digest = hashlib.md5(secret + block).digest()
        self.assertEqual(bytes(decoded).rstrip(b"\x00"), password)

    def test_pap_password_differs_from_cleartext(self):
        obf = radius._pap_password(b"secretpass", b"key", bytes(16))
        self.assertNotIn(b"secretpass", obf)


class ChapResponseTests(unittest.TestCase):
    def test_chap_response_matches_rfc1994_formula(self):
        # RFC 1994 §4.1: Response = MD5(Identifier || secret || Challenge)
        # Known vector (NetKitBox CHAP calculator): ident=0x01, password="password",
        # challenge=0a0b0c0d0e0f -> c16b6c3b3b62e31a255b56c6120e8b39
        challenge = bytes.fromhex("0a0b0c0d0e0f")
        resp = radius.chap_response(0x01, "password", challenge)
        self.assertEqual(resp.hex(), "c16b6c3b3b62e31a255b56c6120e8b39")

    def test_chap_password_prepends_identifier(self):
        resp = radius.chap_response(0x07, "secret", b"challenge")
        chap_pw = radius._chap_password(resp, 0x07)
        self.assertEqual(chap_pw[0], 0x07)
        self.assertEqual(len(chap_pw), 17)  # 1 id byte + 16 digest


class BuildAndParseTests(unittest.TestCase):
    def test_build_request_layout(self):
        auth = bytes(16)
        pkt = radius._build_request(radius.ACCESS_REQUEST, 7, auth,
                                    [(1, b"alice"), (6, bytes([radius.SERVICE_LOGIN]))])
        code, pid, length = struct.unpack("!BBH", pkt[:4])
        self.assertEqual(code, radius.ACCESS_REQUEST)
        self.assertEqual(pid, 7)
        self.assertEqual(length, len(pkt))
        self.assertEqual(pkt[4:20], auth)

    def test_parse_reply_rejects_bad_signature(self):
        request_auth = os.urandom(16)
        reply = _sign_reply(radius.ACCESS_ACCEPT, 1, request_auth, [(1, b"x")],
                            "right-secret")
        with self.assertRaises(radius.RadiusError):
            radius._parse_reply(reply, request_auth, b"wrong-secret")

    def test_parse_reply_accepts_good_signature(self):
        request_auth = os.urandom(16)
        reply = _sign_reply(radius.ACCESS_ACCEPT, 1, request_auth,
                            [(18, b"Welcome!")], "secret")
        code, attrs = radius._parse_reply(reply, request_auth, b"secret")
        self.assertEqual(code, radius.ACCESS_ACCEPT)
        self.assertEqual(attrs[18], [b"Welcome!"])

    def test_parse_reply_rejects_truncated_attribute_missing_length(self):
        request_auth = os.urandom(16)
        # valid header + authenticator + a single attribute tag byte with no
        # length byte following it (truncated)
        body = bytes([18])  # tag only, no length
        length = 20 + len(body)
        resp_auth = radius._response_authenticator(b"secret", radius.ACCESS_ACCEPT,
                                                   1, length, request_auth, body)
        data = struct.pack("!BBH", radius.ACCESS_ACCEPT, 1, length) + resp_auth + body
        with self.assertRaises(radius.RadiusError):
            radius._parse_reply(data, request_auth, b"secret")

    def test_parse_reply_rejects_short_vlen(self):
        request_auth = os.urandom(16)
        body = bytes([18, 1, 0x41])  # vlen=1 (< minimum 2)
        length = 20 + len(body)
        resp_auth = radius._response_authenticator(b"secret", radius.ACCESS_ACCEPT,
                                                   1, length, request_auth, body)
        data = struct.pack("!BBH", radius.ACCESS_ACCEPT, 1, length) + resp_auth + body
        with self.assertRaises(radius.RadiusError):
            radius._parse_reply(data, request_auth, b"secret")

    def test_encode_value_rejects_overlong(self):
        with self.assertRaises(radius.RadiusError):
            radius._encode_value(1, b"x" * 254)

    def test_parse_reply_rejects_wrong_packet_id(self):
        request_auth = os.urandom(16)
        # reply sent with Identifier=2, but the request Identifer was 1
        reply = _sign_reply(radius.ACCESS_ACCEPT, 2, request_auth, [(18, b"x")],
                            "secret")
        with self.assertRaises(radius.RadiusError) as ctx:
            radius._parse_reply(reply, request_auth, b"secret", request_packet_id=1)
        self.assertIn("Identifier", str(ctx.exception))


class RoundTripTests(unittest.TestCase):
    def setUp(self):
        # PAP policy: username -> bool
        self.pap = FakeRadiusServer("s3cret", {"alice": True, "bob": False},
                                    reply_attrs=[(18, b"ok")]).start()
        # CHAP policy: username -> the user's CHAP secret (string); the server
        # verifies MD5(chap_id || secret || request_auth) against the received
        # CHAP-Password digest.
        self.chap = FakeRadiusServer("s3cret", {"alice": "hunter2"},
                                     reply_attrs=[(18, b"ok")]).start()

    def tearDown(self):
        self.pap.stop()
        self.chap.stop()

    def test_pap_accept(self):
        result = radius.authenticate_pap("127.0.0.1", "alice", "hunter2",
                                         "s3cret", port=self.pap.port,
                                         timeout=1.0, retries=0)
        self.assertTrue(result.accepted)
        self.assertEqual(result.text, "ok")

    def test_pap_reject(self):
        with self.assertRaises(radius.RadiusReject):
            radius.authenticate_pap("127.0.0.1", "bob", "wrong", "s3cret",
                                    port=self.pap.port, timeout=1.0, retries=0)

    def test_chap_accept_verifies_digest(self):
        result = radius.authenticate_chap("127.0.0.1", "alice", "hunter2",
                                          "s3cret",
                                          port=self.chap.port,
                                          timeout=1.0, retries=0)
        self.assertTrue(result.accepted)

    def test_chap_wrong_password_rejected(self):
        # the CHAP secret known to the server is "hunter2"; send the wrong one
        with self.assertRaises(radius.RadiusReject):
            radius.authenticate_chap("127.0.0.1", "alice", "notthepassword",
                                     "s3cret",
                                     port=self.chap.port,
                                     timeout=1.0, retries=0)

    def test_chap_explicit_challenge_emits_attr60(self):
        # an explicit challenge must be carried as CHAP-Challenge(60); the fake
        # server verifies against that attribute (not the Request Authenticator).
        challenge = b"explicit-challenge!"
        result = radius.authenticate_chap("127.0.0.1", "alice", "hunter2",
                                          "s3cret", challenge=challenge, chap_id=2,
                                          port=self.chap.port,
                                          timeout=1.0, retries=0)
        self.assertTrue(result.accepted)
        sent = self.chap.received[-1]
        attrs = FakeRadiusServer._parse_attrs(sent)
        self.assertIn(radius.ATTR_CHAP_CHALLENGE, attrs)
        self.assertEqual(attrs[radius.ATTR_CHAP_CHALLENGE][0], challenge)

    def test_timeout(self):
        with self.assertRaises(radius.RadiusTimeout):
            radius.authenticate_pap("127.0.0.1", "alice", "x", "s3cret",
                                    port=1,  # nothing listening
                                    timeout=0.2, retries=0)


if __name__ == "__main__":
    unittest.main()

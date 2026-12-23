"""Minimal RADIUS client (RFC 2865) — PAP and CHAP only.

Reference inspiration (design only, no vendor code): FortiGate's ``radiusd`` /
``radius-das`` cluster for identity/auth, plus ``fssod`` / ``clearpass`` /
``fcnacd``. This is our own small, dependency-free RADIUS *client* written in
pure stdlib, the same way ``oeg.bootstrap`` ships its own YAML subset instead
of a third-party parser. It lets the edge authenticate a user against a
configured RADIUS server (freeRADIUS, etc.) for a captive portal or NAC-style
lab.

Protocol scope (deliberately narrow):

- UDP/1812 (default auth port; RFC 2058 historically 1645).
- Access-Request / Access-Accept / Access-Reject / Access-Challenge.
- PAP (User-Password, RFC 2865 §5.2 — the XOR/padded-MD5 construction) and
  CHAP (CHAP-Password + CHAP-Challenge, RFC 2865 §5.2 / RFC 1994).
- Request Authenticator = 16 random bytes; Response Authenticator =
  MD5(Code + ID + Length + RequestAuth + Attributes + secret) verified
  constant-time.
- Attributes: User-Name(1), User-Password(2), CHAP-Password(3), NAS-IP-Address(4),
  NAS-Port(5), Service-Type(6), Framed-Protocol(7), NAS-Identifier(32),
  Calling-Station-Id(31), plus vendor-neutral reply parsing.

Not covered: EAP (RFC 3579), MSCHAP, retransmission/timeout backoff beyond a
single retry, accounting (RFC 2866), COA/Disconnect (RFC 3576), TLS (RadSec).
These are out of scope for a lab identity feature; the server is assumed to be
a plain PAP/CHAP target on the LAN.

Security note: PAP/MD5 is chosen for lab clarity and interop, not strength.
A real deployment would use EAP/RadSec; this module documents that limit in
its docstring rather than silently pretending otherwise.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import socket
import struct

DEFAULT_PORT = 1812
DEFAULT_TIMEOUT = 3.0
DEFAULT_RETRIES = 1

# attribute type ids
ATTR_USER_NAME = 1
ATTR_USER_PASSWORD = 2
ATTR_CHAP_PASSWORD = 3
ATTR_NAS_IP_ADDRESS = 4
ATTR_NAS_PORT = 5
ATTR_SERVICE_TYPE = 6
ATTR_FRAMED_PROTOCOL = 7
ATTR_CALLING_STATION_ID = 31
ATTR_NAS_IDENTIFIER = 32
ATTR_CHAP_CHALLENGE = 60

# Service-Type values
SERVICE_LOGIN = 1
SERVICE_FRAMED = 2

# packet codes
ACCESS_REQUEST = 1
ACCESS_ACCEPT = 2
ACCESS_REJECT = 3
ACCESS_CHALLENGE = 11

MAX_PACKET = 4096


class RadiusError(RuntimeError):
    pass


class RadiusReject(RadiusError):
    """The server answered Access-Reject."""


class RadiusChallenge(RadiusError):
    """The server answered Access-Challenge (PAP/CHAP cannot continue EAP)."""


class RadiusTimeout(RadiusError):
    """No reply within the retry budget."""


class RadiusAuthResult:
    """A successful (or rejected) authentication with the reply attributes."""

    def __init__(self, accepted: bool, attributes: dict[int, list[bytes]]):
        self.accepted = accepted
        self.attributes = attributes

    @property
    def text(self) -> str:
        """A best-effort human-readable reply (Reply-Message=18), else empty."""
        for t in self.attributes.get(18, []):
            try:
                return t.decode("utf-8")
            except UnicodeDecodeError:
                continue
        return ""


def _encode_value(tag: int, value: bytes) -> bytes:
    if not 0 <= tag <= 255:
        raise RadiusError(f"RADIUS attribute type out of range: {tag}")
    if len(value) > 253:
        raise RadiusError(f"RADIUS attribute value too long ({len(value)} > 253)")
    return bytes([tag, len(value) + 2]) + value


def _pap_password(password: bytes, shared_secret: bytes, authenticator: bytes) -> bytes:
    """RFC 2865 §5.2 — password XOR MD5(secret + authenticator), 16-byte blocks."""
    padded = password
    while len(padded) % 16:
        padded += b"\x00"
    out = bytearray()
    digest = hashlib.md5(shared_secret + authenticator).digest()
    for i in range(0, len(padded), 16):
        block = padded[i:i + 16]
        out += bytes(b ^ digest[j] for j, b in enumerate(block))
        digest = hashlib.md5(shared_secret + block).digest()
    return bytes(out)


def _chap_password(chap_password: bytes, chap_id: int) -> bytes:
    """CHAP-Password = chap_id (1 byte) + CHAP response + optional name."""
    return bytes([chap_id]) + chap_password


def _build_request(code: int, packet_id: int, authenticator: bytes,
                   attributes: list[tuple[int, bytes]]) -> bytes:
    body = b"".join(_encode_value(t, v) for t, v in attributes)
    length = 20 + len(body)
    if length > MAX_PACKET:
        raise RadiusError(f"RADIUS packet too large: {length} bytes")
    return struct.pack("!BBH", code, packet_id, length) + authenticator + body


def _response_authenticator(secret: bytes, code: int, packet_id: int,
                            length: int, request_auth: bytes,
                            attributes: bytes) -> bytes:
    h = hashlib.md5()
    h.update(struct.pack("!BBH", code, packet_id, length))
    h.update(request_auth)
    h.update(attributes)
    h.update(secret)
    return h.digest()


def _parse_reply(data: bytes, request_auth: bytes, shared_secret: bytes,
                 request_packet_id: int | None = None) -> tuple[int, dict[int, list[bytes]]]:
    if len(data) < 20:
        raise RadiusError(f"short RADIUS reply: {len(data)} bytes")
    code, packet_id, length = struct.unpack("!BBH", data[:4])
    if length != len(data) or length > MAX_PACKET:
        raise RadiusError(f"bad RADIUS reply length {length} (got {len(data)})")
    if request_packet_id is not None and packet_id != request_packet_id:
        # RFC 2865 §3: the Identifier must echo the request's Identifier, so a
        # reply from a different transaction is rejected rather than accepted.
        raise RadiusError(
            f"RADIUS reply Identifier {packet_id} does not match request "
            f"Identifier {request_packet_id}")
    resp_auth = data[4:20]
    attributes_blob = data[20:length]
    expected = _response_authenticator(shared_secret, code, packet_id, length,
                                       request_auth, attributes_blob)
    if not hmac.compare_digest(resp_auth, expected):
        raise RadiusError("RADIUS response authenticator mismatch")
    attrs: dict[int, list[bytes]] = {}
    pos = 0
    n = len(attributes_blob)
    while pos < n:
        tag = attributes_blob[pos]
        # need at least 2 bytes (tag + length) for a well-formed attribute
        if pos + 2 > n:
            raise RadiusError("truncated RADIUS attribute (missing length byte)")
        vlen = attributes_blob[pos + 1]
        if vlen < 2:
            raise RadiusError(f"malformed RADIUS attribute length {vlen}")
        if pos + vlen > n:
            raise RadiusError(
                f"truncated RADIUS attribute (value extends past packet: "
                f"{pos}+{vlen} > {n})")
        value = attributes_blob[pos + 2:pos + vlen]
        attrs.setdefault(tag, []).append(value)
        pos += vlen
    return code, attrs


def authenticate_pap(server: str, username: str, password: str, secret: str,
                     nas_identifier: str | None = None,
                     nas_ip: str | None = None,
                     port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT,
                     retries: int = DEFAULT_RETRIES) -> RadiusAuthResult:
    """PAP authentication. Returns RadiusAuthResult on accept, raises RadiusError/
    RadiusReject/RadiusTimeout/RadiusChallenge otherwise."""
    secret_b = secret.encode("utf-8")
    attrs: list[tuple[int, bytes]] = []
    if nas_identifier is not None:
        attrs.append((ATTR_NAS_IDENTIFIER, nas_identifier.encode("utf-8")))
    if nas_ip is not None:
        attrs.append((ATTR_NAS_IP_ADDRESS, socket.inet_aton(nas_ip)))
    attrs.append((ATTR_SERVICE_TYPE, bytes([SERVICE_LOGIN])))

    # PAP needs the request authenticator before it can encode the password,
    # so build that first.
    packet_id = int.from_bytes(os.urandom(1), "big") & 0xFF
    request_auth = os.urandom(16)
    attrs = [(ATTR_USER_NAME, username.encode("utf-8"))] + attrs
    attrs.append((ATTR_USER_PASSWORD,
                  _pap_password(password.encode("utf-8"), secret_b, request_auth)))

    packet = _build_request(ACCESS_REQUEST, packet_id, request_auth, attrs)
    reply_attrs = _roundtrip(server, port, packet, request_auth, secret_b,
                             timeout, retries)
    return RadiusAuthResult(True, reply_attrs)


def chap_response(chap_id: int, password: str, challenge: bytes) -> bytes:
    """RFC 1994 §4.1 CHAP response = MD5(Identifier || secret || Challenge Value).

    ``challenge`` is the authenticator-issued value (for RADIUS, the Request
    Authenticator unless a CHAP-Challenge=60 attribute overrides it). ``password``
    is the CHAP secret shared with the authenticator. The result is the 16-byte
    digest; callers prepend the identifier byte to form the RADIUS CHAP-Password
    value (17 bytes).
    """
    return hashlib.md5(bytes([chap_id]) + password.encode("utf-8") + challenge).digest()


def authenticate_chap(server: str, username: str, password: str, secret: str,
                      challenge: bytes | None = None, chap_id: int = 1,
                      nas_identifier: str | None = None,
                      nas_ip: str | None = None,
                      port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT,
                      retries: int = DEFAULT_RETRIES) -> RadiusAuthResult:
    """CHAP authentication (RFC 1994 / RFC 2865).

    The CHAP challenge is, by default, the RADIUS Request Authenticator
    (RFC 2865 §5.19: when no CHAP-Challenge=60 attribute is present, the
    Request Authenticator is used as the CHAP challenge). Pass an explicit
    ``challenge`` only when relaying a CHAP-Challenge attribute value; in both
    cases the response is MD5(chap_id || secret || challenge) and the
    CHAP-Password is chap_id (1 byte) || response (16 bytes) = 17 bytes.

    The peer never invents its own challenge — CHAP is a challenge/response
    where the challenge originates from the authenticator. Returns
    RadiusAuthResult on accept, raises otherwise.
    """
    secret_b = secret.encode("utf-8")
    packet_id = int.from_bytes(os.urandom(1), "big") & 0xFF
    request_auth = os.urandom(16)

    # RFC 2865 §5.19 / §5.35: when a distinct challenge is supplied, it MUST be
    # carried as a CHAP-Challenge (60) attribute so the server computes the
    # response against the same value; otherwise the Request Authenticator is
    # the CHAP challenge and no CHAP-Challenge attribute is sent.
    explicit_challenge = challenge is not None
    effective_challenge = challenge if explicit_challenge else request_auth
    response = chap_response(chap_id, password, effective_challenge)

    attrs: list[tuple[int, bytes]] = [
        (ATTR_USER_NAME, username.encode("utf-8")),
        (ATTR_CHAP_PASSWORD, _chap_password(response, chap_id)),
        (ATTR_SERVICE_TYPE, bytes([SERVICE_FRAMED])),
    ]
    if explicit_challenge:
        attrs.append((ATTR_CHAP_CHALLENGE, challenge))
    if nas_identifier is not None:
        attrs.append((ATTR_NAS_IDENTIFIER, nas_identifier.encode("utf-8")))
    if nas_ip is not None:
        attrs.append((ATTR_NAS_IP_ADDRESS, socket.inet_aton(nas_ip)))

    packet = _build_request(ACCESS_REQUEST, packet_id, request_auth, attrs)
    reply_attrs = _roundtrip(server, port, packet, request_auth, secret_b,
                             timeout, retries)
    return RadiusAuthResult(True, reply_attrs)


def _roundtrip(server: str, port: int, packet: bytes, request_auth: bytes,
               secret_b: bytes, timeout: float, retries: int) -> dict[int, list[bytes]]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, port))
        data = None
        for attempt in range(retries + 1):
            try:
                data, _ = sock.recvfrom(MAX_PACKET)
                break
            except socket.timeout:
                if attempt == retries:
                    raise RadiusTimeout(
                        f"RADIUS timeout against {server}:{port}")
                sock.sendto(packet, (server, port))
        if data is None:
            raise RadiusTimeout(f"RADIUS timeout against {server}:{port}")
    code, attrs = _parse_reply(data, request_auth, secret_b, packet[1])
    if code == ACCESS_REJECT:
        raise RadiusReject("RADIUS Access-Reject")
    if code == ACCESS_CHALLENGE:
        raise RadiusChallenge("RADIUS Access-Challenge (EAP not supported)")
    if code != ACCESS_ACCEPT:
        raise RadiusError(f"unexpected RADIUS reply code {code}")
    return attrs

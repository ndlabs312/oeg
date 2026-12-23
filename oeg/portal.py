"""Captive portal authenticator — the RADIUS-backed login endpoint.

Reference inspiration (design only): FortiGate's ``fssod`` / ``fcnacd`` /
``clearpass`` identity cluster. This is our own small service that takes
credentials from a portal login and validates them against a configured RADIUS
server using the dependency-free ``oeg.radius`` client.

Design notes (mirroring the rest of oeg):

- The RADIUS *secret* is never required in the committed config. ``auth.radius``
  carries ``secret`` (lab convenience, cleartext in the revision) OR
  ``secret_file`` (an absolute path to a 0600 file, the strong form). When both
  are absent the service refuses to authenticate rather than guessing.
- The portal is loopback-only by policy (the schema only accepts
  ``auth.portal.listen == "127.0.0.1"``); it is meant to sit behind the firewall's
  LAN input policy and a reverse-proxy/TLS terminator, not to be exposed raw.
- Failure modes are explicit: ``PortalError`` (misconfiguration),
  ``radius.RadiusReject`` (bad credentials), ``radius.RadiusTimeout`` (server
  unreachable), ``radius.RadiusChallenge`` (EAP, unsupported) each map to a
  distinct outcome so the caller can log and rate-limit appropriately.
- No password is logged. The username is returned to the caller but never
  persisted by this module.

Not covered: session/cookie state, the walled-garden redirect dance, posture
checks, or a real web UI — a minimal JSON login endpoint is the surface; the
HTML form and firewall redirection are exercised separately in the lab.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from . import radius, schema


class PortalError(RuntimeError):
    pass


def resolve_secret(auth: dict) -> str:
    """Return the RADIUS shared secret from ``auth.radius``.

    Prefers ``secret_file`` (0600) over inline ``secret``. Raises PortalError
    when neither is present or the secret file cannot be read.
    """
    cfg = (auth or {}).get("radius") or {}
    secret_file = cfg.get("secret_file")
    if secret_file:
        path = Path(secret_file)
        try:
            data = path.read_text()
        except OSError as exc:
            raise PortalError(f"cannot read radius secret file: {exc}") from exc
        mode = path.stat().st_mode & 0o077
        if mode:
            raise PortalError(f"radius secret file is not private (mode {mode:04o})")
        return data.strip()
    secret = cfg.get("secret")
    if secret is None:
        raise PortalError("auth.radius has neither secret nor secret_file")
    return secret


def authenticate(auth: dict, username: str, password: str) -> radius.RadiusAuthResult:
    """Validate credentials against the configured RADIUS server (PAP).

    ``auth`` is the ``auth`` section of a committed oeg document. Raises
    PortalError on misconfiguration or those radius exceptions that indicate
    a non-success (RadiusReject, RadiusTimeout, RadiusChallenge).
    """
    cfg = (auth or {}).get("radius") or {}
    host = cfg.get("host")
    if not host:
        raise PortalError("auth.radius.host is required")
    secret = resolve_secret(auth)
    port = cfg.get("port", 1812)
    nas_id = cfg.get("nas_identifier")
    return radius.authenticate_pap(
        host, username, password, secret,
        nas_identifier=nas_id, port=port,
    )


def authenticate_chap(auth: dict, username: str, password: str,
                      challenge: bytes | None = None, chap_id: int = 1) -> radius.RadiusAuthResult:
    """CHAP variant of :func:`authenticate`. When ``challenge`` is None the
    Request Authenticator is used as the CHAP challenge (RFC 2865 §5.19);
    pass ``challenge`` only when relaying a CHAP-Challenge=60 value. A bare web
    form POST has no challenge, so PAP (:func:`authenticate`) is the correct
    choice for a simple portal login."""
    cfg = (auth or {}).get("radius") or {}
    host = cfg.get("host")
    if not host:
        raise PortalError("auth.radius.host is required")
    secret = resolve_secret(auth)
    port = cfg.get("port", 1812)
    nas_id = cfg.get("nas_identifier")
    return radius.authenticate_chap(
        host, username, password, secret,
        challenge=challenge, chap_id=chap_id,
        nas_identifier=nas_id, port=port,
    )


def handle_login(auth: dict, body: str) -> dict:
    """Parse a JSON login body and return a result dict suitable for an HTTP
    response. Never raises for malformed input; returns a ``status``/``error``
    payload instead."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return {"status": "error", "error": "invalid JSON"}
    username = payload.get("username") if isinstance(payload, dict) else None
    password = payload.get("password") if isinstance(payload, dict) else None
    if not isinstance(username, str) or not username:
        return {"status": "error", "error": "username required"}
    if not isinstance(password, str) or not password:
        return {"status": "error", "error": "password required"}

    try:
        result = authenticate(auth, username, password)
    except radius.RadiusReject:
        return {"status": "reject", "username": username}
    except radius.RadiusTimeout as exc:
        return {"status": "error", "error": f"radius timeout: {exc}"}
    except radius.RadiusChallenge:
        return {"status": "error", "error": "EAP challenge unsupported"}
    except PortalError as exc:
        return {"status": "error", "error": str(exc)}

    return {"status": "accept", "username": username,
            "reply": result.text}

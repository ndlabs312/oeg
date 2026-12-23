"""Client for the local privileged runtime apply worker."""
from __future__ import annotations

import json
import socket
from pathlib import Path

MAX_REPLY = 65536


def apply_revision(revision: int, previous: int | None,
                   socket_path: Path = Path("/run/oeg-runtime/apply.sock")) -> dict:
    """Ask the root worker to apply one committed revision.

    Store calls this while holding its exclusive lock. The worker therefore
    receives revision numbers only and reads those immutable revision files
    directly; it must not use Store, which would wait on the caller's lock.
    """
    request = json.dumps({"revision": revision, "previous": previous},
                         separators=(",", ":")).encode() + b"\n"
    if len(request) > 1024:
        raise RuntimeError("runtime apply request is too large")
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(600)
    try:
        client.connect(str(socket_path))
        client.sendall(request)
        chunks = bytearray()
        while len(chunks) <= MAX_REPLY:
            part = client.recv(min(4096, MAX_REPLY + 1 - len(chunks)))
            if not part:
                break
            chunks.extend(part)
            if b"\n" in part:
                break
    except OSError as exc:
        raise RuntimeError(f"runtime apply worker unavailable: {exc}") from exc
    finally:
        client.close()
    if len(chunks) > MAX_REPLY or not chunks.endswith(b"\n"):
        raise RuntimeError("runtime apply worker returned an invalid response")
    try:
        response = json.loads(chunks)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("runtime apply worker returned invalid JSON") from exc
    if not isinstance(response, dict) or type(response.get("ok")) is not bool:
        raise RuntimeError("runtime apply worker returned an invalid response")
    if not response["ok"]:
        raise RuntimeError(str(response.get("error") or "runtime apply failed"))
    return response

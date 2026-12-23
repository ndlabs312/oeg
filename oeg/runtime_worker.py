"""Root-owned local worker for applying committed gateway revisions."""
from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import shutil
from pathlib import Path

from . import schema
from .runtime_lock import runtime_lock
from .store import Store

MAX_DOCUMENT = 1024 * 1024
MAX_REQUEST = 1024
MAX_ERROR = 1200


def _read_at(directory_fd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                 dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{name}: expected a regular, singly linked file")
        if info.st_uid != pwd.getpwnam("oeg").pw_uid or info.st_mode & 0o077:
            raise ValueError(f"{name}: configuration file ownership or mode is unsafe")
        if info.st_size > limit:
            raise ValueError(f"{name}: file is too large")
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > limit:
            raise ValueError(f"{name}: file is too large")
        return bytes(data)
    finally:
        os.close(fd)


def _open_state(state: Path) -> tuple[int, int]:
    state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        state_info = os.fstat(state_fd)
        if (state_info.st_uid != pwd.getpwnam("oeg").pw_uid or
                state_info.st_mode & 0o077):
            raise ValueError("configuration state directory ownership or mode is unsafe")
        committed_fd = os.open("committed", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC |
                               os.O_NOFOLLOW, dir_fd=state_fd)
        committed_info = os.fstat(committed_fd)
        if (committed_info.st_uid != pwd.getpwnam("oeg").pw_uid or
                committed_info.st_mode & 0o022):
            os.close(committed_fd)
            raise ValueError("committed revision directory ownership or mode is unsafe")
    except Exception:
        os.close(state_fd)
        raise
    return state_fd, committed_fd


def _current_revision(state_fd: int) -> int:
    raw = _read_at(state_fd, "current", 32).decode("ascii").strip()
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError("active revision pointer is invalid")
    return int(raw)


def _load_revision(state: Path, revision: int) -> dict:
    if type(revision) is not int or revision < 1 or revision > 999999999:
        raise ValueError("revision must be a positive integer")
    state_fd, committed_fd = _open_state(state)
    try:
        encoded = _read_at(committed_fd, f"{revision:06d}.json", MAX_DOCUMENT)
    finally:
        os.close(committed_fd)
        os.close(state_fd)
    try:
        document = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"revision {revision} is not valid JSON") from exc
    return schema.validate(document)


def _validate_certificate_sources(document: dict) -> None:
    ca = ((document.get("vpn") or {}).get("ca") or {})
    sources = [ca.get(key) for key in ("cert", "node_cert", "node_key") if ca.get(key)]
    if not sources:
        return
    root = Path("/etc/oeg-certs")
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise ValueError("VPN certificate directory /etc/oeg-certs is unavailable") from exc
    if (not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode) or
            root_info.st_uid != 0 or root_info.st_mode & 0o022):
        raise ValueError("VPN certificate directory must be a root-owned, non-writable directory")
    for value in sources:
        if not isinstance(value, str):
            raise ValueError("VPN certificate paths must be strings")
        candidate = Path(value)
        try:
            relative = candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("VPN certificate sources must be under /etc/oeg-certs") from exc
        if not relative.parts or ".." in relative.parts:
            raise ValueError("VPN certificate source path is invalid")
        current = root
        for index, part in enumerate(relative.parts):
            current = current / part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("VPN certificate source paths cannot contain symlinks")
            if index < len(relative.parts) - 1:
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or
                        info.st_mode & 0o022):
                    raise ValueError("VPN certificate directories must be root-owned and non-writable")
        info = current.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
            raise ValueError("VPN certificate sources must be root-owned regular files")


def _apply_one(document: dict, revision: int, runtime_dir: Path) -> str:
    _validate_certificate_sources(document)
    with tempfile.TemporaryDirectory(prefix=f"revision-{revision}-", dir=runtime_dir) as temp:
        state = Path(temp)
        store = Store(state)
        store.commit_document(document, note=f"runtime apply revision {revision}")
        commands = [
            [sys.executable, "-m", "oeg.deploy", "--preflight", "--strict", "--state", str(state)],
            [sys.executable, "-m", "oeg.netd", "--apply", "--state", str(state)],
            [sys.executable, "-m", "oeg.deploy", "--apply", "--strict", "--state", str(state)],
        ]
        outputs = []
        command_env = {**os.environ, "OEG_RUNTIME_LOCK_HELD": "1"}
        for command in commands:
            timeout = 30 if command[2] == "oeg.netd" else (120 if "--apply" in command else 90)
            try:
                result = subprocess.run(command, capture_output=True, text=True,
                                        timeout=timeout, check=False, env=command_env)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{command[2]} timed out while applying revision {revision}") from exc
            output = (result.stdout + "\n" + result.stderr).strip()
            if result.returncode:
                raise RuntimeError(output[-MAX_ERROR:] or
                                   f"{command[2]} failed with status {result.returncode}")
            if output:
                outputs.append(output)
        return "\n".join(outputs)[-MAX_ERROR:]


def _cleanup_interrupted_applies(runtime_dir: Path) -> None:
    """Remove root-owned temporary revisions left by a killed worker process."""
    for path in runtime_dir.iterdir():
        if not path.name.startswith("revision-"):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid == 0:
            shutil.rmtree(path)


def apply_request(state: Path, runtime_dir: Path, revision: int,
                  previous: int | None) -> dict:
    # Store invokes this while holding its own exclusive lock. Fail fast if a
    # boot/manual apply already owns the runtime lock, avoiding lock inversion.
    with runtime_lock(blocking=False):
        return _apply_request_locked(state, runtime_dir, revision, previous)


def _apply_request_locked(state: Path, runtime_dir: Path, revision: int,
                          previous: int | None) -> dict:
    state_fd, committed_fd = _open_state(state)
    try:
        active = _current_revision(state_fd)
    finally:
        os.close(committed_fd)
        os.close(state_fd)
    if active not in {revision, previous}:
        return {"ok": False, "error": "active revision changed during apply; retry from the gateway"}
    if previous is None:
        return {"ok": False,
                "error": "no prior runtime revision exists; bootstrap with the image seed or live console setup before applying changes"}

    try:
        document = _load_revision(state, revision)
        detail = _apply_one(document, revision, runtime_dir)
        return {"ok": True, "revision": revision, "detail": detail}
    except Exception as exc:
        message = str(exc)[:MAX_ERROR]
        if previous == revision:
            return {"ok": False, "error": f"revision {revision} apply failed: {message}; no prior runtime revision was available"}
        try:
            old_document = _load_revision(state, previous)
            _apply_one(old_document, previous, runtime_dir)
        except Exception as restore_exc:
            return {"ok": False, "error": (f"revision {revision} apply failed: {message}; "
                                            f"prior revision {previous} reapply also failed: "
                                            f"{str(restore_exc)[:MAX_ERROR]}")}
        return {"ok": False, "error": (f"revision {revision} apply failed: {message}; "
                                        f"prior revision {previous} was reapplied as a best-effort recovery. "
                                        "Address and route removal is not yet reconciled.")}


class RuntimeRequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        peer_uid = None
        if hasattr(socket, "SO_PEERCRED"):
            try:
                _, peer_uid, _ = struct.unpack(
                    "3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            except OSError:
                return
        if peer_uid != pwd.getpwnam("oeg").pw_uid:
            self._reply({"ok": False, "error": "runtime worker accepts requests only from the oeg service account"})
            return
        line = self.rfile.readline(MAX_REQUEST + 1)
        if not line.endswith(b"\n") or len(line) > MAX_REQUEST:
            self._reply({"ok": False, "error": "invalid runtime apply request"})
            return
        try:
            request = json.loads(line)
            if (not isinstance(request, dict) or set(request) != {"revision", "previous"} or
                    type(request["revision"]) is not int or
                    not 1 <= request["revision"] <= 999999999 or
                    (request["previous"] is not None and
                     (type(request["previous"]) is not int or
                      not 1 <= request["previous"] <= 999999999))):
                raise ValueError("request must identify a revision and previous revision")
            with self.server.apply_lock:
                result = apply_request(self.server.state, self.server.runtime_dir,
                                       request["revision"], request["previous"])
        except Exception as exc:
            result = {"ok": False, "error": str(exc)[:MAX_ERROR]}
        self._reply(result)

    def _reply(self, result: dict):
        self.wfile.write(json.dumps(result, separators=(",", ":")).encode() + b"\n")


class RuntimeServer(socketserver.UnixStreamServer):
    allow_reuse_address = False
    daemon_threads = False

    def __init__(self, address, state: Path, runtime_dir: Path):
        self.state = state
        self.runtime_dir = runtime_dir
        self.apply_lock = threading.Lock()
        super().__init__(str(address), RuntimeRequestHandler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, default=Path("/run/oeg-runtime/apply.sock"))
    parser.add_argument("--state", type=Path, default=Path("/var/lib/oeg"))
    parser.add_argument("--runtime-dir", type=Path, default=Path("/run/oeg-runtime"))
    args = parser.parse_args(argv)
    parent_info = args.socket.parent.lstat()
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != 0 or
            parent_info.st_mode & 0o022):
        parser.error("socket directory must be a root-owned, non-writable directory")
    runtime_info = args.runtime_dir.lstat()
    if (not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != 0 or
            runtime_info.st_mode & 0o022):
        parser.error("runtime directory must be a root-owned, non-writable directory")
    _cleanup_interrupted_applies(args.runtime_dir)
    if os.path.lexists(args.socket):
        info = args.socket.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
            parser.error("refusing to replace a non-root-owned socket path")
        args.socket.unlink()
    server = RuntimeServer(args.socket, args.state, args.runtime_dir)
    os.chown(args.socket, 0, grp.getgrnam("oeg").gr_gid)
    os.chmod(args.socket, 0o660)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            args.socket.unlink()
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    main()

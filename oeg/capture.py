"""Packet capture manager — live diagnostics.

Reference inspiration (design only, no vendor code): FortiGate's ``snifferd`` /
``httpsnifferd`` cluster. This is a thin, least-privilege wrapper around
``tcpdump`` with a bounded, rotating capture directory rather than a
re-implementation of anything.

Design notes (mirroring the rest of oeg):

- No shell. Capture launch and stop use argv lists via ``subprocess`` only.
- Bounded: captures live in ``<state>/captures`` as a fixed ring; the oldest
  file is pruned when the configured limit is reached. Size and count are both
  capped so a runaway capture cannot fill the appliance disk.
- State machine: a capture is ``idle``, ``running`` (child pid + tail of the
  live pcap path), or ``error`` (last failure). ``status()`` is cheap and never
  blocks.
- The process is not orphaning: ``stop()`` SIGTERMs the child, waits briefly,
  then SIGKILLs. A stale pid file is treated as ``idle`` rather than trusted.
- Everything here is unprivileged-safe: capturing on an interface needs
  CAP_NET_RAW/CAP_NET_ADMIN at *launch* time, which the caller (a privileged
  API/deploy path) provides. The module itself makes no assumption about who
  invokes it.

Not covered: TLS decryption, flow reassembly, ring export to an external
collector — those are out of scope for a lab diagnostics feature.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MAX_FILES = 10
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB per file
# A Linux interface name. It is also part of the capture file name.
INTERFACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,14}")


class CaptureError(RuntimeError):
    pass


@dataclass
class CaptureState:
    running: bool = False
    pid: int | None = None
    path: str | None = None
    interface: str | None = None
    filter: str | None = None
    error: str | None = None
    started_at: float | None = None


@dataclass
class CaptureManager:
    """Manage at most one running tcpdump capture under a state dir."""

    state_dir: Path
    max_files: int = DEFAULT_MAX_FILES
    max_bytes: int = DEFAULT_MAX_BYTES
    _proc: subprocess.Popen | None = field(default=None, repr=False)

    @property
    def pid_file(self) -> Path:
        return self.state_dir / "capture.pid"

    @property
    def captures_dir(self) -> Path:
        return self.state_dir / "captures"

    def _resolve_tcpdump(self) -> str:
        import shutil
        path = shutil.which("tcpdump")
        if not path:
            raise CaptureError("tcpdump not installed")
        return path

    def start(self, interface: str, capture_filter: str | None = None) -> CaptureState:
        """Start a capture on ``interface``. Idempotent: if already running,
        return the current state without launching a second process."""
        if not INTERFACE_RE.fullmatch(interface):
            raise CaptureError(f"invalid interface name: {interface!r}")
        if capture_filter and capture_filter.lstrip().startswith("-"):
            raise CaptureError("capture filter must not start with '-'")
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        existing = self.status()
        if existing.running:
            return existing

        path = self.captures_dir / f"{interface}-{int(time.time())}.pcap"
        tcpdump = self._resolve_tcpdump()
        argv = [tcpdump, "-i", interface, "-w", str(path), "-U",
                # tcpdump counts -C in millions of bytes.
                "-C", str(max(1, self.max_bytes // 1_000_000)), "-W", str(self.max_files)]
        if capture_filter:
            argv += ["--", capture_filter]
        try:
            # detach from our file descriptors so the child survives us, but
            # keep the pid so stop() can signal it.
            proc = subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise CaptureError(f"failed to launch tcpdump: {exc}") from exc

        self._proc = proc
        self.pid_file.write_text(f"{proc.pid}\n")
        return CaptureState(running=True, pid=proc.pid, path=str(path),
                            interface=interface, filter=capture_filter,
                            started_at=time.time())

    def status(self) -> CaptureState:
        if self._proc is not None and self._proc.poll() is None:
            return CaptureState(running=True, pid=self._proc.pid)
        if not self.pid_file.is_file():
            return CaptureState(running=False)
        try:
            pid = int(self.pid_file.read_text().strip())
        except (ValueError, OSError):
            return CaptureState(running=False)
        if not _pid_alive(pid):
            self.pid_file.unlink(missing_ok=True)
            return CaptureState(running=False)
        # a live pid we did not launch (e.g. after a process restart): report
        # running with the recorded pid so stop() can terminate it.
        return CaptureState(running=True, pid=pid)

    def stop(self) -> CaptureState:
        state = self.status()
        if not state.running:
            self.pid_file.unlink(missing_ok=True)
            self._proc = None
            return CaptureState(running=False)
        pid = state.pid
        if pid is None:
            self.pid_file.unlink(missing_ok=True)
            self._proc = None
            return CaptureState(running=False)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        # brief grace, then SIGKILL if it ignores the term
        deadline = time.time() + 2.0
        while time.time() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.pid_file.unlink(missing_ok=True)
        self._proc = None
        return CaptureState(running=False)

    def list_captures(self) -> list[dict]:
        """Enumerate capture files (newest first) with sizes and mtimes."""
        if not self.captures_dir.is_dir():
            return []
        out = []
        for p in sorted(self.captures_dir.glob("*.pcap"), key=lambda p: p.stat().st_mtime, reverse=True):
            out.append({"path": str(p), "bytes": p.stat().st_size,
                        "mtime": p.stat().st_mtime})
        return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

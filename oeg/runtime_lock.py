"""Shared serialization for boot-time and interactive runtime changes."""
from __future__ import annotations

import fcntl
import grp
import os
import stat
from contextlib import contextmanager
from pathlib import Path

LOCK_PATH = Path("/run/oeg-runtime/apply.lock")


@contextmanager
def runtime_lock(blocking: bool = True):
    """Take the appliance-wide lock unless the root worker already holds it."""
    if os.environ.get("OEG_RUNTIME_LOCK_HELD") == "1":
        yield
        return
    fd = os.open(LOCK_PATH, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_gid != grp.getgrnam("oeg").gr_gid or info.st_mode & 0o117):
            raise RuntimeError("runtime apply lock has unsafe ownership or permissions")
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, operation)
        except BlockingIOError as exc:
            raise RuntimeError("another runtime apply is in progress; retry after it finishes") from exc
        yield
    finally:
        os.close(fd)

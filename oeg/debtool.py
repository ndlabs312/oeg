"""Read a .deb (ar archive) without external tools.

Used by tests and CI so package checks run on hosts without dpkg-deb/ar.
Only plain ar members are supported (debian-binary, control.tar.*, data.tar.*);
the BSD symbol table and GNU long-name tables are rejected explicitly.
"""

from __future__ import annotations

import tarfile
import io

AR_MAGIC = b"!<arch>\n"
MEMBER_HEADER = 60


class DebError(ValueError):
    pass


def read_members(blob: bytes) -> dict[str, bytes]:
    """Return {member name: payload bytes} for an ar archive."""
    if not blob.startswith(AR_MAGIC):
        raise DebError("not an ar archive")
    off, members = len(AR_MAGIC), {}
    while off < len(blob):
        header = blob[off:off + MEMBER_HEADER]
        if len(header) < MEMBER_HEADER:
            raise DebError(f"truncated member header at offset {off}")
        if header[58:60] != b"`\n":
            raise DebError(f"bad member header terminator at offset {off}")
        name = header[:16].decode("ascii", "replace").strip()
        size_text = header[48:58].decode("ascii", "replace").strip()
        try:
            size = int(size_text)
        except ValueError:
            raise DebError(f"bad member size {size_text!r}") from None
        if name.startswith("#1/"):
            raise DebError("BSD long names are not supported")
        if name in ("/", "//"):
            raise DebError("symbol and long-name tables are not supported")
        name = name.rstrip("/")
        payload = blob[off + MEMBER_HEADER: off + MEMBER_HEADER + size]
        if len(payload) != size:
            raise DebError(f"truncated member {name}")
        members[name] = payload
        off += MEMBER_HEADER + size + (size % 2)
    return members


def read_deb(path) -> dict[str, bytes]:
    with open(path, "rb") as fh:
        return read_members(fh.read())


def read_tar(payload: bytes) -> dict[str, tuple[int, bytes]]:
    """Return {member name: (mode, data)} for a compressed tar payload."""
    out: dict[str, tuple[int, bytes]] = {}
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            handle = tar.extractfile(member)
            out[member.name] = (member.mode & 0o777, handle.read() if handle else b"")
    return out


def read_tar_modes(payload: bytes) -> dict[str, int]:
    """Return {member name: mode} including directories."""
    modes: dict[str, int] = {}
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        for member in tar.getmembers():
            modes[member.name] = member.mode & 0o777
    return modes


def control_fields(control_text: str) -> dict[str, str]:
    """Parse a control stanza into {field: value}; folded lines are joined."""
    fields: dict[str, str] = {}
    key = None
    for line in control_text.splitlines():
        if not line.strip():
            continue
        if line[0] in " \t" and key:
            fields[key] += "\n" + line.strip()
        elif ":" in line:
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
        else:
            raise DebError(f"unparsable control line: {line!r}")
    return fields

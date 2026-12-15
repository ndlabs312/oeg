"""Seed discovery for first boot.

Order of precedence, first hit wins:

  1. explicit path given by the caller (operator override / tests)
  2. an environment override, `OEG_SEED`
  3. `oeg://<url>` in the DHCP 67 bootfile-name option of any DHCPLEASE file
     (dnsmasq format), fetched with urllib only when the scheme is http/https
  4. `/etc/oeg/seed.json`
  5. `/run/oeg/seed.json`

Nothing here verifies signatures — a seed is trusted because it is placed by the
operator (lab) or because it came over a channel the operator controls. Do not
point `oeg://` at an untrusted network: a hostile seed defines the gateway's whole
configuration.

Not covered: DHCP option 66 (TFTP server) parsing, PXE, DHCPv6, multicast boot
service discovery, DNS-SD. No network access happens unless an `oeg://` http(s)
URL is actually found.
"""
from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path

LEASE_DIRS = (Path("/var/lib/misc"), Path("/var/lib/dhcp"))

OPTION67_RE = re.compile(r"dhcp-option\s*=\s*67\s*,\s*(\S+)")
BOOTFILE_RE = re.compile(r"bootfile-name\s*[:=,]\s*(\S+)")  # BOOTP/dnsmasq tag form
OEG_URL_RE = re.compile(r"^oeg://(?P<inner>.+)$")
ALLOWED_SCHEMES = ("http", "https", "file")


class SeedNotFound(RuntimeError):
    pass


def from_lease_files(dirs=LEASE_DIRS) -> str | None:
    """Return the first seed URL advertised via a dnsmasq-style lease file."""
    for directory in dirs:
        if not directory.is_dir():
            continue
        for lease in sorted(directory.glob("*lease*")):
            if not lease.is_file():
                continue
            try:
                text = lease.read_text(errors="replace")
            except OSError:
                continue
            match = OPTION67_RE.search(text) or BOOTFILE_RE.search(text)
            if not match:
                continue
            url = match.group(1)
            inner = OEG_URL_RE.match(url)
            if not inner:
                continue
            candidate = inner.group("inner")
            scheme = candidate.split(":", 1)[0].lower()
            if scheme not in ALLOWED_SCHEMES:
                raise ValueError(f"seed URL scheme {scheme!r} is not allowed")
            return candidate
    return None


def fetch(url: str, timeout: float = 10.0) -> str:
    """Load a seed by URL. Only http/https/file; no redirects to other schemes."""
    scheme = url.split(":", 1)[0].lower()
    if scheme == "file":
        return Path(url.split(":", 1)[1]).read_text()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported seed scheme {scheme!r}")
    # Import here so the module stays importable on a box with no network stack.
    import urllib.request

    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        final = response.geturl()
        if final.split(":", 1)[0].lower() not in ("http", "https"):
            raise ValueError("seed fetch redirected to a disallowed scheme")
        return response.read().decode("utf-8", "strict")


def discover(explicit: str | Path | None = None, lease_dirs=LEASE_DIRS) -> tuple[str, str]:
    """Return (seed_text, source_description)."""
    if explicit:
        path = Path(explicit)
        return path.read_text(), f"explicit:{path}"

    env = os.environ.get("OEG_SEED")
    if env:
        if env.startswith("http://") or env.startswith("https://") or env.startswith("file:"):
            return fetch(env), f"env-url:{env}"
        return Path(env).read_text(), f"env:{env}"

    url = from_lease_files(lease_dirs)
    if url:
        return fetch(url), f"dhcp:{url}"

    for fallback in (Path("/etc/oeg/seed.json"), Path("/run/oeg/seed.json")):
        if fallback.exists():
            return fallback.read_text(), f"local:{fallback}"

    raise SeedNotFound("no seed found (checked --seed, OEG_SEED, DHCP lease files, /etc/oeg, /run/oeg)")


def is_loopback_url(url: str) -> bool:
    """True when a URL points at loopback — useful for a sanity assertion in tests."""
    host = url.split("//", 1)[-1].split("/")[0].split(":")[0]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in ("localhost",)
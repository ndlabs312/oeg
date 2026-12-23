"""Deploy the active gateway revision into the running system.

This is the privileged boot-time integrator that turns a committed oeg document
into live state the unprivileged daemons cannot apply themselves:

  * system hostname  (from ``system.hostname``)
  * firewall         (load the rendered nftables ruleset with ``nft -f``)
  * routing          (install FRR's ``frr.conf``, enable the needed daemons,
                      and reload FRR when BGP is configured)
  * VPN              (install the rendered ``swanctl.conf`` plus a 0600 PSK
                      secrets file, then ``swanctl --load-all`` into charon)

Interface addresses and routes are *not* applied here — ``oeg-netd`` owns layer 3
and runs with only CAP_NET_ADMIN. This service runs as root because setting the
hostname, loading nftables, reloading FRR and talking to charon each need
privileges beyond that unit's bounding set.

Design notes:
  * Idempotent: safe to re-run every boot; each step re-asserts declared state.
  * Best-effort per subsystem: a missing tool (e.g. no charon installed) is a
    SKIP, not a failure. A tool that is present but rejects the config is a
    FAILURE and makes the unit fail so ``systemctl --failed`` surfaces it.
  * ``--print-plan`` (the default) touches nothing and prints the steps.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import configd, render, schema
from .runtime_lock import runtime_lock
from .store import Store, StoreError

FRR_CONF = Path("/etc/frr/frr.conf")
FRR_DAEMONS = Path("/etc/frr/daemons")
SWANCTL_DIR = Path("/etc/swanctl/conf.d")
KEEPALIVED_CONF = Path("/etc/keepalived/keepalived.conf")
DNSMASQ_DIR = Path("/etc/dnsmasq.d")
DNSMASQ_CONF = DNSMASQ_DIR / "oeg.conf"
SNMP_CONF = Path("/etc/snmp/snmpd.conf")
SFLOW_CONF = Path("/etc/hsflowd.conf")
CHRONY_CONF = Path("/etc/chrony/chrony.conf")
HOSTS = Path("/etc/hosts")
HOSTNAME = Path("/etc/hostname")
# What deploy has installed (path -> step). Root-owned, like its directory: the
# state directory is writable by the oeg user and must not steer deletions.
MANIFEST = Path("/etc/oeg/owned.json")
# Root-only copies of files that existed before OEG first overwrote them. Kept
# out of the state directory (writable by the oeg user) and out of every daemon's
# include directory.
ORIG_DIR = Path("/etc/oeg/owned-orig")


class DeployError(RuntimeError):
    pass


def _load_doc(state: Path) -> tuple[dict, int]:
    store = Store(state)
    rev = store.current()
    if rev is None:
        raise DeployError("no committed revision to deploy")
    return schema.validate(store.load()), rev


# --------------------------------------------------------------------------
# Individual steps. Each returns a human-readable result string and, in apply
# mode, performs its action. ``run`` executes a command and raises DeployError
# with the captured stderr on failure.
# --------------------------------------------------------------------------

def _run(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise DeployError(f"{cmd[0]} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def step_hostname(doc: dict, apply: bool, hosts: Path | None = None) -> str:
    hosts = hosts or HOSTS
    name = (doc.get("system") or {}).get("hostname")
    if not name:
        return "hostname: none in config (skip)"
    if not apply:
        return f"hostname: set to {name} (+ /etc/hostname, /etc/hosts 127.0.1.1)"
    if shutil.which("hostnamectl"):
        try:
            _run(["hostnamectl", "set-hostname", name])
        except DeployError:
            _hostname_fallback(name, hosts)
    else:
        _hostname_fallback(name, hosts)
    _rewrite_hosts(name, hosts)
    return f"hostname: {name}"


def _hostname_fallback(name: str, hosts: Path) -> None:
    HOSTNAME.write_text(name + "\n")
    if shutil.which("hostname"):
        _run(["hostname", name])


def _rewrite_hosts(name: str, hosts: Path) -> None:
    """Keep a single ``127.0.1.1 <hostname>`` line, Debian convention."""
    try:
        lines = hosts.read_text().splitlines()
    except FileNotFoundError:
        lines = ["127.0.0.1\tlocalhost"]
    kept = [ln for ln in lines if ln.split()[:1] != ["127.0.1.1"]]
    kept.append(f"127.0.1.1\t{name}")
    hosts.write_text("\n".join(kept) + "\n")


def step_firewall(state: Path, apply: bool) -> str:
    nft_file = state / "rendered" / "firewall.nft"
    if not shutil.which("nft"):
        return "firewall: nft not installed (skip)"
    if not nft_file.is_file():
        return "firewall: no rendered ruleset (skip)"
    if not apply:
        return f"firewall: nft -f {nft_file}"
    _run(["nft", "-f", str(nft_file)])
    return "firewall: nftables ruleset loaded (table inet oeg)"


# --------------------------------------------------------------------------
# Ownership manifest: MANIFEST maps installed path -> step, so that removing a
# section can undo exactly what deploy installed.
# --------------------------------------------------------------------------

def _installable(step: str) -> dict[Path, bool]:
    """Every path ``step`` may install -> whether a pre-existing file there is
    someone else's (back it up) rather than an earlier OEG output.

    Defence in depth: this fixed set, not the manifest alone, bounds what root
    will touch.
    """
    swanctl = SWANCTL_DIR.parent
    return {
        "dhcp": {_dnsmasq_target(): False},
        "snmp": {SNMP_CONF: True},
        "sflow": {SFLOW_CONF: True},
        "ntp": {CHRONY_CONF: True},
        "routing": {FRR_CONF: True},
        "vpn": {SWANCTL_DIR / "oeg.conf": False,
                SWANCTL_DIR / "oeg-secrets.conf": False,
                swanctl / "x509ca" / "ca.crt": True,
                swanctl / "x509" / "node.crt": True,
                swanctl / "private" / "node.key": True},
        "ha": {KEEPALIVED_CONF: True},
    }[step]


def _read_manifest() -> dict[str, str]:
    try:
        data = json.loads(MANIFEST.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise DeployError(f"ownership manifest is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise DeployError("ownership manifest is unreadable: not an object")
    return data


def _write_manifest(data: dict[str, str]) -> None:
    path = MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic replace: never write through a symlink planted at the target.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".owned-")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _backup_path(target: Path) -> Path:
    return ORIG_DIR / str(target).strip("/").replace("/", "_")


def _copy_keeping_owner(src: Path, dst: Path) -> None:
    info = src.stat()
    shutil.copy2(src, dst)
    try:
        os.chown(dst, info.st_uid, info.st_gid)
    except PermissionError:
        pass  # unprivileged test run


def _claim(step: str, target: Path) -> None:
    """Record ownership *before* writing, so a failed install is still undone."""
    owned = _read_manifest()
    if str(target) in owned:
        return
    backup = _backup_path(target)
    if _installable(step)[target] and target.is_file() and not backup.exists():
        ORIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _copy_keeping_owner(target, backup)
    owned[str(target)] = step
    _write_manifest(owned)


# step -> (binaries, unit). vpn is handled through swanctl: step_vpn only loads
# into a running charon, so stopping its unit would break re-adding a tunnel.
_DAEMONS = {
    "dhcp": (("dnsmasq",), "dnsmasq"),
    "snmp": (("snmpd",), "snmpd"),
    "sflow": (("hsflowd",), "hsflowd"),
    "ntp": (("chronyd", "chrony"), "chronyd"),
    "routing": (("vtysh",), "frr"),
    "ha": (("keepalived",), "keepalived"),
}


def _remove_owned(step: str, apply: bool) -> str | None:
    """Undo what ``step`` installed earlier. None when it owns nothing."""
    owned = _read_manifest()
    recorded = sorted(path for path, owner in owned.items() if owner == step)
    if not recorded:
        return None
    allowed = {str(path): path for path in _installable(step)}
    foreign = [path for path in recorded if path not in allowed]
    if foreign:
        raise DeployError(f"{step}: manifest lists paths this step never installs: {', '.join(foreign)}")
    if not apply:
        return f"{step}: section removed, would remove {', '.join(recorded)}"

    # Stop the daemon first: if that fails, the entries stay and are retried.
    vpn_live = step == "vpn" and bool(shutil.which("swanctl"))
    if vpn_live:
        conf = SWANCTL_DIR / "oeg.conf"
        if str(conf) in recorded and conf.is_file():
            for name in re.findall(r"^  (\S+) \{$", conf.read_text(), re.MULTILINE):
                try:
                    _run(["swanctl", "--terminate", "--ike", name])
                except DeployError:
                    pass  # no established SA under that name
    elif step in _DAEMONS:
        binaries, unit = _DAEMONS[step]
        if shutil.which("systemctl") and any(shutil.which(b) for b in binaries):
            _run(["systemctl", "disable", "--now", unit])

    for name in recorded:
        target, backup = allowed[name], _backup_path(allowed[name])
        target.unlink(missing_ok=True)
        if backup.is_file():
            _copy_keeping_owner(backup, target)
    if vpn_live:
        _run(["swanctl", "--load-all", "--clear"])
    # Forget only after everything succeeded.
    for name in recorded:
        _backup_path(allowed[name]).unlink(missing_ok=True)
        del owned[name]
    _write_manifest(owned)
    return f"{step}: section removed, undid {', '.join(recorded)}"


def _install_service_config(rendered: Path, target: Path, unit: str, step: str) -> None:
    """Install a generated daemon config with the common root-owned mode."""
    _claim(step, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered.read_text())
    if shutil.which("chown"):
        try:
            _run(["chown", "root:root", str(target)])
        except DeployError:
            # Match the existing FRR path: an unprivileged lab test or a
            # filesystem without the root account should not hide the daemon
            # syntax failure that systemd will report.
            pass
    target.chmod(0o644)
    if shutil.which("systemctl"):
        _run(["systemctl", "restart", unit])


def _dnsmasq_target() -> Path:
    """Honor tests or downstream packaging that redirect either path constant."""
    if DNSMASQ_CONF.parent == Path("/etc/dnsmasq.d") and DNSMASQ_DIR != Path("/etc/dnsmasq.d"):
        return DNSMASQ_DIR / "oeg.conf"
    return DNSMASQ_CONF


def step_dhcp(doc: dict, state: Path, apply: bool) -> str:
    """Install the shared dnsmasq file for DHCP/RA and DNS."""
    rendered = state / "rendered" / "dnsmasq.conf"
    if not rendered.is_file():
        return _remove_owned("dhcp", apply) or "dhcp: no rendered DHCP/DNS config (skip)"
    if not shutil.which("dnsmasq"):
        return "dhcp: dnsmasq not installed (skip)"
    scopes = len(((doc.get("dhcp") or {}).get("scopes") or []))
    resolver = bool(doc.get("dns"))
    target = _dnsmasq_target()
    if not apply:
        return f"dhcp: install {target} ({scopes} scope(s), resolver {'present' if resolver else 'absent'}), restart dnsmasq"
    DNSMASQ_DIR.mkdir(parents=True, exist_ok=True)
    _install_service_config(rendered, target, "dnsmasq", "dhcp")
    return f"dhcp: dnsmasq installed ({scopes} scope(s), resolver {'present' if resolver else 'absent'}), dnsmasq restarted"


def step_snmp(doc: dict, state: Path, apply: bool) -> str:
    config = (doc.get("monitoring") or {}).get("snmp")
    if not config:
        return _remove_owned("snmp", apply) or "snmp: no SNMP configured (skip)"
    if not shutil.which("snmpd"):
        return "snmp: snmpd not installed (skip)"
    rendered = state / "rendered" / "snmpd.conf"
    if not rendered.is_file():
        return "snmp: no rendered config (skip)"
    managers = len(config.get("managers") or [])
    if not apply:
        return f"snmp: install {SNMP_CONF} ({managers} manager(s)), restart snmpd"
    _install_service_config(rendered, SNMP_CONF, "snmpd", "snmp")
    return f"snmp: snmpd config installed ({managers} manager(s)), snmpd restarted"


def step_sflow(doc: dict, state: Path, apply: bool) -> str:
    config = (doc.get("monitoring") or {}).get("sflow")
    if not config:
        return _remove_owned("sflow", apply) or "sflow: no sFlow configured (skip)"
    if not shutil.which("hsflowd"):
        return "sflow: hsflowd not installed (skip)"
    rendered = state / "rendered" / "sflow.conf"
    if not rendered.is_file():
        return "sflow: no rendered config (skip)"
    if not apply:
        return f"sflow: install {SFLOW_CONF}, restart hsflowd"
    _install_service_config(rendered, SFLOW_CONF, "hsflowd", "sflow")
    return "sflow: hsflowd config installed, hsflowd restarted"


def step_ntp(doc: dict, state: Path, apply: bool) -> str:
    servers = (doc.get("system") or {}).get("ntp") or []
    if not servers:
        return _remove_owned("ntp", apply) or "ntp: no NTP sources configured (skip)"
    if not shutil.which("chronyd") and not shutil.which("chrony"):
        return "ntp: chrony not installed (skip)"
    rendered = state / "rendered" / "chrony.conf"
    if not rendered.is_file():
        return "ntp: no rendered config (skip)"
    if not apply:
        return f"ntp: install {CHRONY_CONF} ({len(servers)} source(s)), restart chronyd"
    _install_service_config(rendered, CHRONY_CONF, "chronyd", "ntp")
    return f"ntp: chrony config installed ({len(servers)} source(s)), chronyd restarted"


def step_frr(doc: dict, state: Path, apply: bool) -> str:
    frr_conf = state / "rendered" / "frr.conf"
    if not frr_conf.is_file():
        return (_remove_owned("routing", apply)
                or "routing: no BGP/OSPF/BFD configured (skip)")
    if not shutil.which("vtysh") or not FRR_DAEMONS.parent.is_dir():
        return "routing: FRR not installed (skip)"
    daemons = _frr_daemons(doc)
    if not apply:
        names = ", ".join(daemons) or "none"
        return f"routing: install {FRR_CONF}, enable {names}, reload frr"
    _enable_frr_daemons(tuple(daemons))
    _claim("routing", FRR_CONF)
    FRR_CONF.write_text(frr_conf.read_text())
    if shutil.which("chown"):
        try:
            _run(["chown", "frr:frr", str(FRR_CONF)])
        except DeployError:
            pass
    FRR_CONF.chmod(0o640)
    if shutil.which("systemctl"):
        # A restart (not reload) is required: FRR first starts at boot before
        # the daemons are enabled, so only `restart` re-reads /etc/frr/daemons
        # and launches the newly-enabled daemon. `reload` also needs the
        # frr-pythontools package, which the image does not ship.
        _run(["systemctl", "restart", "frr"])
    names = ", ".join(daemons) or "none"
    return f"routing: frr.conf installed, enabled {names}, FRR restarted"


def _frr_daemons(doc: dict) -> list[str]:
    """Map configured routing protocols to the FRR daemons that serve them."""
    routing = doc.get("routing") or {}
    out = []
    if routing.get("bgp"):
        out.append("bgpd")
    if routing.get("ospf"):
        out.append("ospfd")
    if routing.get("bfd"):
        out.append("bfdd")
    return out


def _enable_frr_daemons(names: tuple[str, ...]) -> None:
    """Flip ``<daemon>=no`` to ``=yes`` in /etc/frr/daemons for the given daemons."""
    if not names:
        return
    if not FRR_DAEMONS.is_file():
        raise DeployError(f"cannot enable {', '.join(names)}: {FRR_DAEMONS} is missing")
    out = []
    wanted = set(names)
    for line in FRR_DAEMONS.read_text().splitlines():
        key = line.split("=", 1)[0].strip()
        if key in wanted and line.strip().startswith(key + "="):
            out.append(f"{key}=yes")
        else:
            out.append(line)
    FRR_DAEMONS.write_text("\n".join(out) + "\n")


def _swanctl_secrets(doc: dict) -> str | None:
    """Render a swanctl secrets{} block from the tunnels' PSKs (render.strongswan
    deliberately keeps PSKs out of the connection file)."""
    tunnels = [t for t in ((doc.get("vpn") or {}).get("tunnels") or []) if t.get("psk")]
    if not tunnels:
        return None
    lines = ["secrets {"]
    for t in tunnels:
        lines.append(f"  ike-{t['name']} {{")
        lines.append(f"    secret = \"{t['psk']}\"")
        lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def step_vpn(doc: dict, state: Path, apply: bool) -> str:
    tunnels = (doc.get("vpn") or {}).get("tunnels") or []
    if not tunnels:
        return _remove_owned("vpn", apply) or "vpn: no tunnels configured (skip)"
    swan_file = state / "rendered" / "swanctl.conf"
    if not shutil.which("swanctl") or not swan_file.is_file():
        return "vpn: swanctl/charon not installed (skip)"
    secrets = _swanctl_secrets(doc)
    ca = (doc.get("vpn") or {}).get("ca") or {}
    use_pubkey = bool(ca.get("cert") and ca.get("node_cert") and ca.get("node_key"))
    if not apply:
        n = len(tunnels)
        auth = "pubkey" if use_pubkey else f"{sum(bool(t.get('psk')) for t in tunnels)} PSK(s)"
        return f"vpn: install swanctl.conf ({auth}), load {n} connection(s)"
    # Certificates first: missing material must not leave a new connection file.
    if use_pubkey:
        _place_certs(ca)
    SWANCTL_DIR.mkdir(parents=True, exist_ok=True)
    _claim("vpn", SWANCTL_DIR / "oeg.conf")
    (SWANCTL_DIR / "oeg.conf").write_text(swan_file.read_text())
    sec = SWANCTL_DIR / "oeg-secrets.conf"
    if secrets is not None:
        _claim("vpn", sec)
        # Private from the first byte, not world-readable until the chmod.
        sec.touch(mode=0o600, exist_ok=True)
        sec.chmod(0o600)
        sec.write_text(secrets)
    else:
        sec.unlink(missing_ok=True)
    _run(["swanctl", "--load-all"])
    return f"vpn: {len(tunnels)} connection(s) loaded into charon"


def _place_certs(ca: dict) -> None:
    """Copy CA/node certificate material into strongSwan's swanctl key dirs.

    Paths come from ``vpn.ca.{cert,node_cert,node_key}`` (source files on the
    appliance, typically written at first boot). The node key is placed under
    /etc/swanctl/private/ with mode 0600; certs under x509ca/ and x509/.
    """
    swanctl = SWANCTL_DIR.parent
    src = {k: Path(ca[k]) for k in ("cert", "node_cert", "node_key") if ca.get(k)}
    missing = [f"vpn.ca.{k} ({p})" for k, p in src.items() if not p.is_file()]
    if missing:
        raise DeployError(f"vpn: certificate material not found: {', '.join(missing)}")
    for sub in ("x509ca", "x509", "private"):
        (swanctl / sub).mkdir(parents=True, exist_ok=True)
    dst = swanctl / "private" / "node.key"
    for target in (swanctl / "x509ca" / "ca.crt", swanctl / "x509" / "node.crt", dst):
        _claim("vpn", target)
    shutil.copy2(src["cert"], swanctl / "x509ca" / "ca.crt")
    shutil.copy2(src["node_cert"], swanctl / "x509" / "node.crt")
    dst.touch(mode=0o600, exist_ok=True)
    dst.chmod(0o600)
    shutil.copyfile(src["node_key"], dst)


def step_ha(doc: dict, state: Path, apply: bool) -> str:
    vrrp = (doc.get("ha") or {}).get("vrrp") or []
    if not vrrp:
        return _remove_owned("ha", apply) or "ha: no VRRP instances configured (skip)"
    ha_file = state / "rendered" / "keepalived.conf"
    if not shutil.which("keepalived") or not ha_file.is_file():
        return "ha: keepalived not installed (skip)"
    if not apply:
        return f"ha: install {KEEPALIVED_CONF}, restart keepalived ({len(vrrp)} instance(s))"
    _claim("ha", KEEPALIVED_CONF)
    KEEPALIVED_CONF.parent.mkdir(parents=True, exist_ok=True)
    KEEPALIVED_CONF.write_text(ha_file.read_text())
    KEEPALIVED_CONF.chmod(0o640)
    if shutil.which("systemctl"):
        _run(["systemctl", "restart", "keepalived"])
    return f"ha: {len(vrrp)} VRRP instance(s) installed, keepalived restarted"


def step_linkd(doc: dict, state: Path, apply: bool) -> str:
    monitors = doc.get("link_monitor") or []
    if not monitors:
        return "linkd: no link monitors configured (skip)"
    if not apply:
        return f"linkd: monitor {len(monitors)} link(s) via oeg-linkd"
    from . import linkd
    try:
        monitors_obj = linkd.load_monitors(doc)
        out = state / "rendered"
        out.mkdir(parents=True, exist_ok=True)
        (out / "link-state.json").write_text(linkd.render_state(monitors_obj))
    except Exception as exc:  # a malformed monitor set must not gate the boot
        raise DeployError(f"linkd: {exc}") from exc
    return f"linkd: {len(monitors)} link monitor(s) registered"


# --------------------------------------------------------------------------

STEPS = ("hostname", "firewall", "dhcp", "snmp", "sflow", "ntp", "routing", "vpn", "ha", "linkd")


def _required_steps(doc: dict) -> set[str]:
    """Features that must not silently succeed when their daemon is absent."""
    required = set()
    firewall = doc.get("firewall") or {}
    if firewall.get("zones") or firewall.get("policies") or firewall.get("nat"):
        required.add("firewall")
    if ((doc.get("dhcp") or {}).get("scopes") or doc.get("dns") or
            (doc.get("diagnostics") or {}).get("tftp")):
        required.add("dhcp")
    monitoring = doc.get("monitoring") or {}
    if monitoring.get("snmp"):
        required.add("snmp")
    if monitoring.get("sflow"):
        required.add("sflow")
    if (doc.get("system") or {}).get("ntp"):
        required.add("ntp")
    routing = doc.get("routing") or {}
    if routing.get("bgp") or routing.get("ospf") or routing.get("bfd"):
        required.add("routing")
    if (doc.get("vpn") or {}).get("tunnels"):
        required.add("vpn")
    if (doc.get("ha") or {}).get("vrrp"):
        required.add("ha")
    if doc.get("link_monitor"):
        required.add("link_monitor")
    interfaces = doc.get("interfaces") or []
    if any(i.get("role") == "wan" and
           (not i.get("address") or str(i.get("address")).startswith("0."))
           for i in interfaces if isinstance(i, dict)):
        required.add("wan_dhcp")
    system = doc.get("system") or {}
    # Debian's base image already runs in UTC. Treat that seed/default value as
    # satisfied; reject a requested non-UTC zone until an apply step exists.
    if system.get("timezone") and system.get("timezone") != "UTC":
        required.add("timezone")
    logging_config = doc.get("logging") or {}
    if logging_config.get("syslog") or logging_config.get("flows"):
        required.add("logging")
    capture = (doc.get("diagnostics") or {}).get("capture") or {}
    if capture:
        required.add("capture_limits")
    return required


def _missing_runtime_features(doc: dict) -> list[str]:
    """Return configured features that cannot run on this image."""
    missing = []
    checks = {
        "firewall": shutil.which("nft") is not None,
        "dhcp": shutil.which("dnsmasq") is not None,
        "snmp": shutil.which("snmpd") is not None,
        "sflow": shutil.which("hsflowd") is not None,
        "ntp": shutil.which("chronyd") is not None or shutil.which("chrony") is not None,
        "routing": (shutil.which("vtysh") is not None and FRR_DAEMONS.parent.is_dir()),
        "vpn": shutil.which("swanctl") is not None,
        "ha": shutil.which("keepalived") is not None,
        # These schema/UI features do not yet have an active runtime adapter.
        "link_monitor": False,
        "wan_dhcp": False,
        "timezone": False,
        "logging": False,
        "capture_limits": False,
    }
    for feature in sorted(_required_steps(doc)):
        if not checks.get(feature, True):
            missing.append(feature)
    return missing


def preflight(state: Path, strict: bool = False) -> list[str]:
    """Render and syntax-check the selected revision without changing runtime state."""
    doc, rev = _load_doc(state)
    configd.apply_config(doc, rev, state, check=True)
    missing = _missing_runtime_features(doc) if strict else []
    if missing:
        raise DeployError("configured features are unavailable or unsupported: " + ", ".join(missing))
    return [f"render and syntax checks passed for revision {rev}"]


def deploy(state: Path, apply: bool, strict: bool = False) -> list[tuple[str, str, str]]:
    """Run every step. Returns (name, status, detail) rows where status is one of
    OK / SKIP / PLAN / FAIL. Raises DeployError if the render preflight or any
    step fails (so the boot unit fails loudly)."""
    doc, rev = _load_doc(state)
    rows: list[tuple[str, str, str]] = []
    failures: list[str] = []
    required = _required_steps(doc) if strict else set()

    # Render + validate + publish to <state>/rendered so firewall/routing/vpn
    # steps have files to load (firstboot commits without rendering).
    # Apply mode always preflights: each checker is gated on its own tool, so a
    # missing nft must not also switch off the FRR/dnsmasq/keepalived checks.
    try:
        configd.apply_config(doc, rev, state, check=apply)
        rows.append(("render", "OK" if apply else "PLAN", f"published {state/'rendered'}"))
    except Exception as exc:  # a bad render/validate is fatal to a deploy
        raise DeployError(f"render failed: {exc}") from exc

    def record(name: str, fn):
        try:
            detail = fn()
            skipped = detail.endswith("(skip)")
            status = "PLAN" if not apply else ("SKIP" if skipped else "OK")
            rows.append((name, status, detail))
            if apply and skipped and name in required:
                failures.append(f"{name}: configured feature is unavailable ({detail})")
        except (DeployError, OSError) as exc:
            # An unwritable target is this step's failure, not a reason to
            # abandon the remaining steps with a traceback.
            failures.append(f"{name}: {exc}")
            rows.append((name, "FAIL", str(exc)))

    record("hostname", lambda: step_hostname(doc, apply))
    record("firewall", lambda: step_firewall(state, apply))
    record("dhcp", lambda: step_dhcp(doc, state, apply))
    record("snmp", lambda: step_snmp(doc, state, apply))
    record("sflow", lambda: step_sflow(doc, state, apply))
    record("ntp", lambda: step_ntp(doc, state, apply))
    record("routing", lambda: step_frr(doc, state, apply))
    record("vpn", lambda: step_vpn(doc, state, apply))
    record("ha", lambda: step_ha(doc, state, apply))
    record("linkd", lambda: step_linkd(doc, state, apply))

    if failures:
        err = DeployError("; ".join(failures))
        err.rows = rows  # type: ignore[attr-defined]
        raise err
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", type=Path, default=Path("/var/lib/oeg"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="deploy to the running system")
    action.add_argument("--print-plan", dest="apply", action="store_false", help="show the plan (default)")
    parser.set_defaults(apply=False)
    parser.add_argument("--strict", action="store_true",
                        help="fail when a configured feature's runtime is unavailable")
    parser.add_argument("--preflight", action="store_true",
                        help="render and check configuration without changing runtime state")
    args = parser.parse_args(argv)
    try:
        if args.preflight:
            for detail in preflight(args.state, strict=args.strict):
                print(detail)
            return 0
        if args.apply and os.environ.get("OEG_RUNTIME_LOCK_HELD") != "1":
            with runtime_lock():
                rows = deploy(args.state, args.apply, strict=args.strict)
        else:
            rows = deploy(args.state, args.apply, strict=args.strict)
    except (DeployError, StoreError, ValueError, OSError, RuntimeError) as exc:
        # deploy() raises after running every step, so partial progress stands;
        # print whatever it attached, then the error.
        if getattr(exc, "rows", None):
            for name, status, detail in exc.rows:  # type: ignore[attr-defined]
                print(f"[{status:4}] {name}: {detail}")
        print(f"oeg-deploy: {exc}", file=sys.stderr)
        return 1
    for name, status, detail in rows:
        print(f"[{status:4}] {name}: {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

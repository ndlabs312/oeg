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
import shutil
import subprocess
import sys
from pathlib import Path

from . import configd, render, schema
from .store import Store, StoreError

FRR_CONF = Path("/etc/frr/frr.conf")
FRR_DAEMONS = Path("/etc/frr/daemons")
SWANCTL_DIR = Path("/etc/swanctl/conf.d")
HOSTS = Path("/etc/hosts")
HOSTNAME = Path("/etc/hostname")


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


def step_frr(doc: dict, state: Path, apply: bool) -> str:
    frr_conf = state / "rendered" / "frr.conf"
    if not frr_conf.is_file():
        return "routing: no BGP configured (skip)"
    if not shutil.which("vtysh") or not FRR_DAEMONS.parent.is_dir():
        return "routing: FRR not installed (skip)"
    if not apply:
        return f"routing: install {FRR_CONF}, enable bgpd, reload frr"
    _enable_frr_daemons(("bgpd",))
    FRR_CONF.write_text(frr_conf.read_text())
    if shutil.which("chown"):
        try:
            _run(["chown", "frr:frr", str(FRR_CONF)])
        except DeployError:
            pass
    FRR_CONF.chmod(0o640)
    if shutil.which("systemctl"):
        # A restart (not reload) is required: FRR first starts at boot before
        # bgpd is enabled, so only `restart` re-reads /etc/frr/daemons and
        # launches the newly-enabled daemon. `reload` also needs the
        # frr-pythontools package, which the image does not ship.
        _run(["systemctl", "restart", "frr"])
    return "routing: frr.conf installed, bgpd enabled, FRR restarted"


def _enable_frr_daemons(names: tuple[str, ...]) -> None:
    """Flip ``<daemon>=no`` to ``=yes`` in /etc/frr/daemons for the given daemons."""
    if not FRR_DAEMONS.is_file():
        return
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
        return "vpn: no tunnels configured (skip)"
    swan_file = state / "rendered" / "swanctl.conf"
    if not shutil.which("swanctl") or not swan_file.is_file():
        return "vpn: swanctl/charon not installed (skip)"
    secrets = _swanctl_secrets(doc)
    if not apply:
        n = len(tunnels)
        return f"vpn: install swanctl.conf + {sum(bool(t.get('psk')) for t in tunnels)} PSK(s), load {n} connection(s)"
    SWANCTL_DIR.mkdir(parents=True, exist_ok=True)
    (SWANCTL_DIR / "oeg.conf").write_text(swan_file.read_text())
    sec = SWANCTL_DIR / "oeg-secrets.conf"
    if secrets is not None:
        sec.write_text(secrets)
        sec.chmod(0o600)
    else:
        sec.unlink(missing_ok=True)
    _run(["swanctl", "--load-all"])
    return f"vpn: {len(tunnels)} connection(s) loaded into charon"


# --------------------------------------------------------------------------

STEPS = ("hostname", "firewall", "routing", "vpn")


def deploy(state: Path, apply: bool) -> list[tuple[str, str, str]]:
    """Run every step. Returns (name, status, detail) rows where status is one of
    OK / SKIP / PLAN / FAIL. Raises DeployError only if a step with a present
    tool rejected the configuration (so the boot unit fails loudly)."""
    doc, rev = _load_doc(state)
    rows: list[tuple[str, str, str]] = []
    failures: list[str] = []

    # Render + validate + publish to <state>/rendered so firewall/routing/vpn
    # steps have files to load (firstboot commits without rendering).
    try:
        if apply:
            configd.apply_config(doc, rev, state, check=bool(shutil.which("nft")))
        else:
            configd.apply_config(doc, rev, state, check=False)
        rows.append(("render", "OK" if apply else "PLAN", f"published {state/'rendered'}"))
    except Exception as exc:  # a bad render/validate is fatal to a deploy
        raise DeployError(f"render failed: {exc}") from exc

    def record(name: str, fn):
        try:
            detail = fn()
            status = "PLAN" if not apply else ("SKIP" if detail.endswith("(skip)") else "OK")
            rows.append((name, status, detail))
        except DeployError as exc:
            failures.append(f"{name}: {exc}")
            rows.append((name, "FAIL", str(exc)))

    record("hostname", lambda: step_hostname(doc, apply))
    record("firewall", lambda: step_firewall(state, apply))
    record("routing", lambda: step_frr(doc, state, apply))
    record("vpn", lambda: step_vpn(doc, state, apply))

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
    args = parser.parse_args(argv)
    try:
        rows = deploy(args.state, args.apply)
    except (DeployError, StoreError, ValueError) as exc:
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

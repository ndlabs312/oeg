"""oegd-configd — the configuration daemon.

Subcommands:
  show              print the active revision
  set <file>        load a document as the candidate (validated immediately)
  commit [--note]   promote the candidate to a new revision and apply it
  rollback [rev]    re-apply a revision (default: previous)
  discard           drop the candidate
  journal           print the audit log
  lint <file>       validate without touching the store

By default, render subsystem configs, check the nftables and FRR syntax when
the tools are installed, and publish to <state>/rendered/. StrongSwan connection
loading is a separate guest integration step. `--no-apply` publishes the
rendered files without invoking the syntax checkers.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from pathlib import Path

from . import render, schema
from .store import Store, StoreError


def apply_config(doc: dict, rev: int, state: Path, check: bool = True) -> list[str]:
    out = state / "rendered"
    configs = {
        "firewall.nft": render.nftables(doc),
        "frr.conf": render.frr(doc),
        "swanctl.conf": render.strongswan(doc),
        "keepalived.conf": render.keepalived(doc),
        "dnsmasq.conf": render.dnsmasq(doc),
        "snmpd.conf": render.snmp(doc),
        "sflow.conf": render.sflow(doc),
        "chrony.conf": render.chrony(doc),
    }
    results = []
    state.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".render-", dir=state) as stage:
        staging = Path(stage)
        for name, config in configs.items():
            if config is not None:
                (staging / name).write_text(config)
        if check:
            results.extend(_check_rendered(staging, configs["frr.conf"] is not None))

        out.mkdir(parents=True, exist_ok=True)
        for name, config in configs.items():
            target = out / name
            if config is None:
                target.unlink(missing_ok=True)
                if name == "frr.conf":
                    results.append("no routing protocol (BGP/OSPF/BFD) configured")
                elif name == "keepalived.conf":
                    results.append("no VRRP instances configured")
                elif name == "dnsmasq.conf":
                    results.append("no DHCP/DNS configured")
                elif name == "snmpd.conf":
                    results.append("no SNMP configured")
                elif name == "sflow.conf":
                    results.append("no sFlow configured")
                elif name == "chrony.conf":
                    results.append("no NTP configured")
                else:
                    results.append("none configured")
            else:
                (staging / name).replace(target)
                results.append(f"wrote {target}")
    return results


def _check_rendered(staging: Path, has_bgp: bool) -> list[str]:
    results = []
    nft, frr = (staging / name for name in ("firewall.nft", "frr.conf"))
    if shutil.which("nft"):
        command = ["nft", "-c", "-f", str(nft)]
        env = {**os.environ, "LC_ALL": "C"}
        proc = subprocess.run(command, capture_output=True, text=True, env=env)
        if proc.returncode and "Operation not permitted" in proc.stderr and shutil.which("unshare"):
            proc = subprocess.run(
                ["unshare", "--user", "--map-root-user", "--net", *command],
                capture_output=True, text=True, env=env,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"nft validation failed: {proc.stderr.strip()}")
        results.append("nft --check passed")
    if has_bgp and shutil.which("vtysh"):
        proc = subprocess.run(["vtysh", "-C", "-f", str(frr)], capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"frr validation failed: {proc.stderr.strip()}")
        results.append("frr config passed")

    # Preflight syntax checks for the Tier 1/2 daemons that have a one-shot
    # --test / -t mode. snmpd and hsflowd have no clean check-the-config-only
    # flag (they start daemons), so they are deliberately skipped and only
    # surface at `systemctl restart` — documented, not silently omitted.
    checks = [
        ("dnsmasq", "dnsmasq.conf", ["--test", "-C", "{file}"]),
        ("keepalived", "keepalived.conf", ["-t", "-f", "{file}"]),
        ("chronyd", "chrony.conf", ["-p", "-f", "{file}"]),
    ]
    for tool, rendered_name, args in checks:
        cfg = staging / rendered_name
        if not cfg.is_file():
            continue  # not configured; nothing to check
        if not shutil.which(tool):
            continue  # daemon not installed; the deploy step will skip too
        command = [tool, *[a.replace("{file}", str(cfg)) for a in args]]
        proc = subprocess.run(command, capture_output=True, text=True,
                              env={**os.environ, "LC_ALL": "C"})
        if proc.returncode != 0:
            raise RuntimeError(f"{tool} validation failed: {(proc.stderr or proc.stdout).strip()}")
        results.append(f"{tool} config passed")
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="oegd-configd")
    parser.add_argument("--state", default="/var/lib/oeg", type=Path)
    parser.add_argument("--no-apply", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("show")
    sub.add_parser("discard")
    sub.add_parser("journal")
    s_set = sub.add_parser("set")
    s_set.add_argument("file", type=Path)
    s_commit = sub.add_parser("commit")
    s_commit.add_argument("--note", default="")
    s_rb = sub.add_parser("rollback")
    s_rb.add_argument("rev", nargs="?", type=int)
    s_lint = sub.add_parser("lint")
    s_lint.add_argument("file", type=Path)

    args = parser.parse_args(argv)
    state = args.state
    state.mkdir(parents=True, exist_ok=True)

    apply_fn = None
    if not args.no_apply:
        def apply_fn(doc, rev):  # noqa: E306 - small closure
            apply_config(doc, rev, state)
    else:
        def apply_fn(doc, rev):  # render-only: no syntax checks, no daemon contact
            apply_config(doc, rev, state, check=False)
    store = Store(state, apply=apply_fn)

    try:
        if args.cmd == "show":
            rev = store.current()
            if rev is None:
                print("no committed revision")
                return 1
            print(f"# revision {rev}")
            print(json.dumps(store.load(rev), indent=2, sort_keys=True))
            return 0

        if args.cmd == "set":
            doc = json.loads(args.file.read_text())
            store.set_candidate(doc)
            print(f"candidate set from {args.file}")
            return 0

        if args.cmd == "commit":
            rev = store.commit(note=args.note)
            print(f"committed revision {rev}")
            return 0

        if args.cmd == "rollback":
            rev = store.rollback(args.rev)
            print(f"now active: revision {rev}")
            return 0

        if args.cmd == "discard":
            store.discard()
            print("candidate discarded")
            return 0

        if args.cmd == "journal":
            for row in store.journal():
                print(json.dumps(row, sort_keys=True))
            return 0

        if args.cmd == "lint":
            doc = json.loads(args.file.read_text())
            schema.validate(doc)
            print("valid")
            return 0
    except (schema.SchemaError, StoreError, FileNotFoundError, json.JSONDecodeError) as exc:
        if isinstance(exc, schema.SchemaError):
            print("invalid configuration:", file=sys.stderr)
            for problem in exc.problems:
                print(f"  - {problem}", file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())

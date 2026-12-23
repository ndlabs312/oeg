"""Apply the active gateway's interface addresses and routes.

This boot-time service enables configured links and replaces declared static
addresses and routes. DHCP leases, removal of stale entries, and daemon reloads
are separate integration steps.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import netcfg, schema
from .runtime_lock import runtime_lock
from .store import Store, StoreError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("/var/lib/oeg"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="apply the active revision")
    action.add_argument("--print-plan", dest="apply", action="store_false", help="show the plan (default)")
    parser.set_defaults(apply=False)
    args = parser.parse_args(argv)

    try:
        if args.apply and os.environ.get("OEG_RUNTIME_LOCK_HELD") != "1":
            with runtime_lock():
                return _run(args)
        return _run(args)
    except (OSError, RuntimeError) as exc:
        print(f"oeg-netd: {exc}", file=sys.stderr)
        return 1


def _run(args):
    try:
        if not (args.state / "current").is_file():
            raise StoreError("no committed revision")
        doc = schema.validate(Store(args.state).load())
        commands = netcfg.ip_commands(doc) if doc.get("interfaces") else []
        dhcp = netcfg.dhcp_wan(doc)
        if not args.apply:
            print(json.dumps({"commands": commands, "dhcp": dhcp}, indent=2))
            return 0
        for command in commands:
            subprocess.run(command, check=True)
        for interface in dhcp:
            print(f"{interface['device']}: waiting for an external DHCP client", file=sys.stderr)
    except (OSError, ValueError, StoreError, subprocess.CalledProcessError) as exc:
        print(f"oeg-netd: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

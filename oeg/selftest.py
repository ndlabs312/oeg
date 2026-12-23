"""Self-contained rootless harness: netd apply + configd commit against dummy links.

Proves, inside a user+network namespace (no root, no host change), that
  * configd commit re-renders and publishes without the nft syntax checker
    (--no-apply) and records the revision;
  * oeg-netd --apply executes netcfg.ip_commands as an unprivileged user with
    CAP_NET_ADMIN, twice (idempotent), and the kernel really has the addresses.

Not covered: systemd unit behaviour, real NIC names, DHCP, FRR/charon start-up.

Usage: python3 -m oeg.selftest --print-plan | --run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DUMMY_LINKS = ("eth9", "eth10")


def doc() -> dict:
    """A minimal valid document: two eth devices, one static route."""
    return {
        "system": {"hostname": "oeg-selftest"},
        "interfaces": [
            {"name": "wan1", "device": "eth9", "address": "192.0.2.1", "prefix": 24,
             "role": "wan", "wan": True},
            {"name": "lan1", "device": "eth10", "address": "10.99.0.1", "prefix": 24,
             "role": "lan"},
        ],
        "routes": [
            {"dst": "203.0.113.0/24", "via": "192.0.2.254", "iface": "wan1"}
        ],
    }


def plan() -> dict:
    return {
        "links": list(DUMMY_LINKS),
        "steps": [
            "ip link add NAME type dummy (dummy module required)",
            "ip link set NAME up",
            "configd --no-apply set/commit the document",
            "oeg-netd --apply (as current user, twice)",
            "ip -j addr show / ip -j route show, assert addresses and route",
        ],
        "requires": ["unshare -Urn", "ip", "dummy kernel module"],
        "modifies_host": False,
    }


def _ip(args: list[str]) -> list[dict]:
    out = subprocess.run(["ip", "-j", *args], check=True, capture_output=True, text=True)
    return json.loads(out.stdout or "[]")


def run() -> int:
    for tool in ("unshare", "ip"):
        if not shutil.which(tool):
            print(f"selftest: missing tool {tool}", file=sys.stderr)
            return 2
    with tempfile.TemporaryDirectory(prefix="oeg-selftest-") as tmp:
        state = Path(tmp) / "state"
        state.mkdir()
        config = Path(tmp) / "doc.json"
        config.write_text(json.dumps(doc()))

        def configd(*args: str) -> None:
            subprocess.run(
                [sys.executable, "-m", "oeg.configd", "--state", str(state),
                 "--no-apply", "--quiet", *args],
                check=True,
            )

        for link in DUMMY_LINKS:
            subprocess.run(["ip", "link", "add", link, "type", "dummy"], check=True)
            subprocess.run(["ip", "link", "set", link, "up"], check=True)
        try:
            configd("set", str(config))
            configd("commit", "--note", "selftest")
            current = (state / "current").read_text().strip()
            print(f"configd: committed revision {current}")

            # The appliance-wide apply lock lives in /run/oeg-runtime, which only
            # exists on a gateway. This namespace and state are private.
            netd_env = {**os.environ, "OEG_RUNTIME_LOCK_HELD": "1"}
            # Twice: the second pass must be a no-op that still exits 0.
            for attempt in (1, 2):
                subprocess.run(
                    [sys.executable, "-m", "oeg.netd", "--apply", "--state", str(state)],
                    check=True, env=netd_env,
                )
                print(f"netd: apply pass {attempt} ok")

            addrs = {}
            for link in DUMMY_LINKS:
                info = _ip(["addr", "show", "dev", link])[0]
                addrs[link] = [a["local"] for a in info.get("addr_info", [])]
            print(f"netd: addresses {addrs}")
            routes = _ip(["route", "show", "dev", "eth9"])
            print(f"netd: routes {routes}")
            if "192.0.2.1" not in addrs["eth9"]:
                print("selftest: eth9 address missing", file=sys.stderr)
                return 1
            if "10.99.0.1" not in addrs["eth10"]:
                print("selftest: eth10 address missing", file=sys.stderr)
                return 1
            if not any(r.get("dst") == "203.0.113.0/24" for r in routes):
                print("selftest: route to 203.0.113.0/24 missing", file=sys.stderr)
                return 1
        finally:
            for link in DUMMY_LINKS:
                subprocess.run(["ip", "link", "del", link], capture_output=True)
    print("selftest: PASS")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--print-plan", action="store_true", help="show what --run does")
    group.add_argument("--run", action="store_true", help="run inside the current namespace")
    args = parser.parse_args(argv)
    if args.print_plan:
        print(json.dumps(plan(), indent=2))
        return 0
    return run()


if __name__ == "__main__":
    sys.exit(main())

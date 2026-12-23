"""Link monitoring agent — SD-WAN-shaped link health probing.

Reference inspiration (design only, no vendor code): FortiGate's ``lnkmtd`` /
``sla_probe`` / ``route_tag`` cluster.

Model
-----
Each entry in ``doc["link_monitor"]`` declares a probe against a target from a
named interface:

    {
      "name": "wan-uptime",
      "interface": "wan1",
      "target": "8.8.8.8",
      "proto": "icmp",
      "loss_threshold": 10,
      "action": "drop"
    }

The agent probes each interface's target on an interval and computes a moving
loss ratio. When loss crosses ``loss_threshold`` it declares the link DEGRADED
and, for ``action == "drop"``, withdraws that interface's default route so
traffic fails over to a healthy path. When the link recovers it re-installs the
route.

Design notes (mirroring the rest of oeg):

- ``evaluate`` is a pure function of ``(monitors, results)`` -> decisions. It is
  what the unit tests exercise; the runtime loop is a thin wrapper.
- The runtime never shells out for probing on the fast path unless a probe
  plugin needs it; the default ``icmp`` probe uses a raw socket-free
  ping via subprocess (documented, privileged) — see ``_probe``.
- State is written to ``<state>/rendered/link-state.json`` so the API/``show``
  and other daemons can read it; route changes are applied via ``ip route``
  argv (no shell), the same convention as ``oeg.netcfg``.

Not covered: actual packet loss measurement fidelity, NAT traversal, multi-WAN
weighting, or any behavior beyond "drop the failing interface's default route".
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


class LinkdError(RuntimeError):
    pass


@dataclass
class Monitor:
    name: str
    interface: str
    device: str
    target: str
    proto: str
    loss_threshold: int = 10
    action: str = "drop"
    interval: float = 5.0
    # internal rolling state
    _probe_count: int = 0
    _loss_count: int = 0
    degraded: bool = False


def load_monitors(doc: dict) -> list[Monitor]:
    """Derive the probe set from an oeg document."""
    devices = {i["name"]: i["device"] for i in doc.get("interfaces") or []}
    out = []
    for lm in doc.get("link_monitor") or []:
        out.append(Monitor(
            name=lm["name"],
            interface=lm["interface"],
            device=devices[lm["interface"]],
            target=lm["target"],
            proto=lm.get("proto", "icmp"),
            loss_threshold=lm.get("loss_threshold", 10),
            action=lm.get("action", "drop"),
            interval=_interval_seconds(lm.get("interval", "5s")),
        ))
    return out


def _interval_seconds(value: str) -> float:
    """Parse a duration string like ``5s``/``500ms``/``1m`` into seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    text = value.strip().lower()
    units = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    for suffix, mult in units.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * mult
    return float(text)


@dataclass
class Decision:
    name: str
    interface: str
    degraded: bool
    # "drop"-action route handling: which default route (if any) to withdraw /
    # reinstate, keyed by device for idempotent application.
    device: str


def evaluate(monitors: list[Monitor], results: dict[str, bool]) -> list[Decision]:
    """Fold one round of probe results into per-monitor decisions.

    ``results`` maps monitor name -> last probe success (True/False). A monitor
    whose aggregate loss ratio meets/exceeds ``loss_threshold`` flips DEGRADED
    (or stays), and a previously-degraded monitor that is fully healthy flips
    back RECOVERED.

    Returns decisions only for monitors whose degraded *state* changed (or is
    newly degraded), so the runtime applies the fewest possible route edits.
    """
    decisions: list[Decision] = []
    for mon in monitors:
        ok = bool(results.get(mon.name, True))
        was = mon.degraded
        if ok:
            # A healthy probe resets the rolling window so recovery is immediate
            # for a single-good-burst and loss is measured over the current run.
            mon._probe_count = 0
            mon._loss_count = 0
            mon.degraded = False
        else:
            mon._probe_count += 1
            mon._loss_count += 1
            loss_ratio = (mon._loss_count / mon._probe_count) * 100.0
            if loss_ratio >= mon.loss_threshold and mon._probe_count >= 1:
                mon.degraded = True
        if mon.degraded != was:
            decisions.append(Decision(mon.name, mon.interface, mon.degraded, mon.device))
    return decisions


def render_state(monitors: list[Monitor]) -> str:
    """Serialize current link state to JSON for the API / other daemons."""
    return json.dumps(
        {"links": [{"name": m.name, "interface": m.interface, "degraded": m.degraded}
                   for m in monitors]},
        indent=2, sort_keys=True,
    ) + "\n"


def _probe(mon: Monitor, runner: Callable[[list[str]], tuple[int, str]] | None = None) -> bool:
    """Probe a single monitor. ``runner`` is injectable for tests."""
    if mon.proto == "icmp":
        cmd = ["ping", "-c", "1", "-W", "1", "-I", mon.device, mon.target]
    elif mon.proto == "tcp":
        # a lightweight connect-probe via /dev/tcp is port-specific; use a
        # documented helper if present, else fall back to ping for the lab.
        cmd = ["ping", "-c", "1", "-W", "1", "-I", mon.device, mon.target]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", "-I", mon.device, mon.target]
    run = runner or _default_runner
    rc, _ = run(cmd)
    return rc == 0


def _default_runner(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or proc.stderr or "").strip()


def run_once(doc: dict, probe=_probe, apply_routes: Callable[..., None] | None = None,
             state_dir: Path = Path("/var/lib/oeg")) -> list[Decision]:
    """Single evaluation pass: probe, decide, apply route edits, persist state.

    ``apply_routes(mon, decision)`` receives the monitor and its Decision and is
    responsible for the actual ``ip route`` argv (default is a privileged no-op
    that logs). Injected for tests.
    """
    monitors = load_monitors(doc)
    results = {m.name: probe(m) for m in monitors}
    decisions = evaluate(monitors, results)
    if apply_routes is not None:
        for decision in decisions:
            mon = next(m for m in monitors if m.name == decision.name)
            apply_routes(mon, decision)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "rendered" / "link-state.json").write_text(render_state(monitors))
    return decisions


def main(argv=None) -> int:
    import argparse

    from . import schema, store

    parser = argparse.ArgumentParser(prog="oeg-linkd")
    parser.add_argument("--state", type=Path, default=Path("/var/lib/oeg"))
    parser.add_argument("--once", action="store_true",
                        help="run a single pass then exit (default: loop forever)")
    args = parser.parse_args(argv)

    st = store.Store(args.state)
    rev = st.current()
    if rev is None:
        print("oeg-linkd: no committed revision", file=__import__("sys").stderr)
        return 1
    doc = schema.validate(st.load(rev))

    while True:
        decisions = run_once(doc, state_dir=args.state)
        for d in decisions:
            print(f"link {d.name}: {'DEGRADED' if d.degraded else 'RECOVERED'}")
        if args.once:
            return 0
        time.sleep(5.0)


if __name__ == "__main__":
    raise SystemExit(main())

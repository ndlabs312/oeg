"""End-to-end lab check: every node of a scenario → validate → render → mesh plan
→ nft syntax (when permitted).

This is the acceptance gate for a topology: if it exits 0, every node's config is
schema-valid, renders into all three subsystem configs without raising, the mesh
planner can compute full reachability, and (if run as root/pkexec) nftables accepts
the generated ruleset.

Usage:
  python3 -m oeg.labcheck                     # all examples/scenario_*.json
  python3 -m oeg.labcheck FILE [FILE ...]
  python3 -m oeg.labcheck --no-nft            # skip kernel-dependent checks
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from . import mesh, render, schema

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def check_scenario(path: Path, nft: bool) -> list[str]:
    doc = json.loads(path.read_text())
    problems: list[str] = []
    nodes = doc.get("nodes") or {}
    if not nodes:
        return [f"{path.name}: no nodes"]

    # Validate all nodes before passing the topology to the renderers or planner.
    for name, node_doc in nodes.items():
        try:
            schema.validate(node_doc)
        except schema.SchemaError as exc:
            problems += [f"{path.name}/{name}: {p}" for p in exc.problems]
    if problems:
        return problems

    rulesets = {}
    for name, node_doc in nodes.items():
        for renderer in (render.nftables, render.frr, render.strongswan):
            try:
                config = renderer(node_doc)
                if renderer is render.nftables:
                    rulesets[name] = config
            except render.RenderError as exc:
                problems.append(f"{path.name}/{name}: {renderer.__name__}: {exc}")

    # 3. mesh reachability
    try:
        plan = mesh.plan(nodes)
    except mesh.MeshError as exc:
        problems.append(f"{path.name}: mesh plan: {exc}")
        plan = {}
    for name, expect in (doc.get("expect") or {}).get("reach", {}).items():
        got = plan.get(name, {}).get("reaches", [])
        if sorted(got) != sorted(expect):
            problems.append(f"{path.name}/{name}: reach {got} != expected {expect}")

    # 4. nftables syntax (needs privileges; skips cleanly without them)
    if nft:
        for name, ruleset in rulesets.items():
            with tempfile.NamedTemporaryFile("w", suffix=".nft", delete=False) as fh:
                fh.write(ruleset)
                tmp = Path(fh.name)
            try:
                proc = subprocess.run(["nft", "-c", "-f", str(tmp)], capture_output=True, text=True)
                if proc.returncode != 0:
                    err = proc.stderr.strip().splitlines()
                    reason = err[-1] if err else "unknown"
                    if "Operation not permitted" in proc.stderr:
                        print(f"  nft: skipped for {path.name}/{name} (requires root)")
                    else:
                        problems.append(f"{path.name}/{name}: nft -c: {reason}")
            finally:
                tmp.unlink(missing_ok=True)

    return problems


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    nft = "--no-nft" not in args
    args = [a for a in args if a != "--no-nft"]
    targets = [Path(a) for a in args] or sorted(EXAMPLES.glob("scenario_*.json"))
    if not targets:
        print("no scenarios found", file=sys.stderr)
        return 2

    failed = 0
    for path in targets:
        print(f"== {path.name} ==")
        problems = check_scenario(path, nft)
        if problems:
            failed += 1
            for p in problems:
                print(f"  FAIL {p}")
        else:
            doc = json.loads(path.read_text())
            print(f"  OK ({len(doc.get('nodes') or {})} nodes)")
    print(f"\n{len(targets) - failed}/{len(targets)} scenarios passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

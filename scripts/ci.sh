#!/usr/bin/env bash
# OpenEdge Gate offline CI.
#
# Steps: unit tests, schema+render of examples, nft syntax check when
# privileged, labcheck, image recipe offline smoke, rootless namespace selftest
# and package build. No network. Exit non-zero on the first failing step.
set -euo pipefail
cd "$(dirname "$0")/.."

usage() {
  cat <<'EOF'
Usage: ci.sh [--help] [--print-plan] [--quick]

  --print-plan  list the steps and exit
  --quick       skip the namespace selftest (needs unshare -Urn and CAP_NET_ADMIN
                in a user namespace; unavailable on some kernels)
  --help        this text
EOF
}

quick=0
while (($#)); do
  case "$1" in
    --help|-h) usage; exit 0;;
    --print-plan)
      cat <<'EOF'
1. python3 -m unittest discover -s tests -v
2. validate and render every non-scenario example -> rendered/*.nft
3. nft -c -f on each rendered file when uid 0 and nft present, else labcheck --no-nft
4. python3 -m oeg.labcheck (scenario fixtures)
5. bash image/smoke.sh (offline image-recipe checks)
6. unshare -Urn: python3 -m oeg.selftest --run (skipped with --quick)
7. bash packaging/build-deb.sh --print-plan + offline package tests
EOF
      exit 0;;
    --quick) quick=1; shift;;
    *) usage >&2; exit 2;;
  esac
done

step() { printf '\n== %s ==\n' "$*"; }

step 'Unit tests'
python3 -m unittest discover -s tests -v

step 'Validate and render examples'
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
python3 - "$tmp" <<'PY'
import json, sys
from pathlib import Path
from oeg import schema, render
count = 0
for p in sorted(Path('examples').glob('*.json')):
    if p.name.startswith('scenario_'):
        continue
    doc = json.loads(p.read_text())
    schema.validate(doc)
    nft = render.nftables(doc)
    if nft is not None:
        (Path(sys.argv[1]) / (p.stem + '.nft')).write_text(nft)
    for name, fn in (('frr', render.frr), ('strongswan', render.strongswan)):
        try:
            fn(doc)
        except render.RenderError as exc:
            print(f'render.{name}({p.name}) failed: {exc}', file=sys.stderr)
            sys.exit(1)
    count += 1
    print('validated', p)
print(f'{count} example(s) validated')
PY

step 'Firewall syntax and scenarios'
if [ "$(id -u)" -eq 0 ] && command -v nft >/dev/null 2>&1; then
  for file in "$tmp"/*.nft; do
    [ -e "$file" ] || continue
    nft -c -f "$file"
    echo "nft -c ok: $(basename "$file")"
  done
  python3 -m oeg.labcheck
else
  echo 'nft -c skipped (needs root + nft); running labcheck without nft'
  python3 -m oeg.labcheck --no-nft
fi

step 'Image recipe (offline)'
bash image/smoke.sh

step 'Namespace selftest (configd commit + netd apply, rootless)'
if ((quick)); then
  echo 'skipped (--quick)'
elif ! command -v unshare >/dev/null 2>&1; then
  echo 'skipped (unshare not installed)'
elif unshare -Urn true 2>/dev/null; then
  unshare -Urn bash -c 'ip link set lo up 2>/dev/null || true; python3 -m oeg.selftest --run'
else
  echo 'skipped (this kernel does not allow user+network namespaces)'
fi

step 'Package'
bash packaging/build-deb.sh --print-plan
echo '(package payload assertions run inside the unit-test step: tests/test_packaging.py)'

step 'Runtime import hygiene'
python3 scripts/imports.py

printf '\nci: all steps passed\n'

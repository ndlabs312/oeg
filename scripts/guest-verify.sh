#!/usr/bin/env bash
# Verify on a booted OEG guest what the offline tests can only mock.
#
#   OEG_GUEST=1 guest-verify.sh       # as root, on a DISPOSABLE guest
#
# DISRUPTIVE: it runs oeg-deploy, commits documents with one section removed
# (tunnels, routing and VRRP drop), then re-commits the original document.
# Anywhere else it prints SKIP and exits 0.
set -uo pipefail

state=${OEG_STATE:-/var/lib/oeg}
deploy=/usr/lib/oeg/oeg-deploy
manifest=/etc/oeg/owned.json

# TODO (proposed, not implemented): deploy on commit, so that removing a section
# takes effect without a reboot. Recipe for a later round:
#
#   # oeg-deploy.path
#   [Path]
#   PathChanged=/var/lib/oeg/current
#   Unit=oeg-redeploy.service
#   [Install]
#   WantedBy=multi-user.target
#
#   # oeg-redeploy.service
#   [Service]
#   Type=oneshot
#   ExecStart=/usr/lib/oeg/oeg-deploy --apply --state /var/lib/oeg
#
# A separate service is needed because oeg-deploy.service has
# RemainAfterExit=yes: starting an already-active oneshot does nothing. Guest
# tests needed: the trigger fires on commit, rapid commits are not dropped or
# rate-limited, and it does not race the boot-time deploy.

skip() { echo "SKIP: $*"; exit 0; }
[ "${OEG_GUEST:-}" = 1 ] || skip "not marked as a disposable guest (set OEG_GUEST=1)"
[ "$(id -u)" -eq 0 ] || skip "needs root"
[ -x "$deploy" ] || skip "$deploy not installed"
[ -f "$state/current" ] || skip "no committed revision in $state"

fail=0
ok()   { echo "PASS: $*"; }
bad()  { echo "FAIL: $*"; fail=1; }
note() { echo "SKIP: $*"; }
check() { local label=$1; shift; if "$@" >/dev/null 2>&1; then ok "$label"; else bad "$label"; fi; }
have() { command -v "$1" >/dev/null 2>&1; }

check 'deploy applies the current revision' "$deploy" --apply --state "$state"

# Each rendered file, checked by the daemon that will read it.
r=$state/rendered
accepts() {  # <tool> <file> <command...>
  local tool=$1 file=$2; shift 2
  if ! have "$tool"; then note "$tool not installed"
  elif [ ! -f "$r/$file" ]; then note "$file not configured"
  else check "$tool accepts $file" timeout 20 "$@"
  fi
}
accepts nft        firewall.nft    nft -c -f "$r/firewall.nft"
accepts vtysh      frr.conf        vtysh -C -f "$r/frr.conf"
accepts dnsmasq    dnsmasq.conf    dnsmasq --test -C "$r/dnsmasq.conf"
accepts keepalived keepalived.conf keepalived -t -f "$r/keepalived.conf"
accepts chronyd    chrony.conf     chronyd -p -f "$r/chrony.conf"
accepts swanctl    swanctl.conf    swanctl --load-all

# chrony flag behaviour and unit names.
if have chronyd && [ -f "$r/chrony.conf" ]; then
  if timeout 10 chronyd -t -f "$r/chrony.conf" >/dev/null 2>&1; then
    bad 'chronyd -t -f unexpectedly succeeded (-t should take a timeout)'
  else
    ok 'chronyd -t -f is rejected, as expected'
  fi
  check 'systemctl restart chrony' systemctl restart chrony
  check 'systemctl restart chronyd (the name deploy uses)' systemctl restart chronyd
else
  note 'chrony checks'
fi
for pair in dnsmasq.conf:dnsmasq snmpd.conf:snmpd sflow.conf:hsflowd \
            chrony.conf:chronyd frr.conf:frr keepalived.conf:keepalived; do
  file=${pair%:*} unit=${pair#*:}
  [ -f "$r/$file" ] && systemctl cat "$unit" >/dev/null 2>&1 &&
    check "$unit is active with $file" systemctl is-active "$unit"
done

# Ownership manifest: removing a section must undo exactly its own paths.
commit() {  # commit a document file as the service user, so the API keeps access
  runuser -u oeg -- python3 -c '
import json, sys
from oeg.store import Store
Store(sys.argv[1]).commit_document(json.load(sys.stdin), "guest-verify")' "$state" < "$1"
}
tmp=$(mktemp -d)
python3 -c 'import json,sys; from oeg.store import Store
print(json.dumps(Store(sys.argv[1]).load()))' "$state" > "$tmp/original.json" || exit 1
restore() {
  commit "$tmp/original.json" && "$deploy" --apply --state "$state" >/dev/null ||
    echo "WARNING: restore failed; original document kept in $tmp/original.json" >&2
}
restore_and_clean() { restore && rm -rf "$tmp"; }
trap restore_and_clean EXIT

owned() {  # paths the manifest lists for a step
  python3 -c 'import json,sys
for p, s in json.load(open(sys.argv[1])).items():
    if s == sys.argv[2]: print(p)' "$manifest" "$1" 2>/dev/null
}

for spec in vpn:vpn: routing:routing:frr ha:ha:keepalived dhcp:dhcp,dns:dnsmasq \
            snmp:monitoring.snmp:snmpd sflow:monitoring.sflow:hsflowd \
            ntp:system.ntp:chronyd; do
  IFS=: read -r step keys unit <<< "$spec"
  paths=$(owned "$step")
  if [ -z "$paths" ]; then note "$step owns nothing on this guest"; continue; fi
  others=$(python3 -c 'import json,sys
for p, s in sorted(json.load(open(sys.argv[1])).items()):
    if s != sys.argv[2]: print(p)' "$manifest" "$step")
  python3 -c 'import json,sys
doc = json.load(open(sys.argv[1]))
for key in sys.argv[2].split(","):
    parent, _, child = key.partition(".")
    doc.get(parent, {}).pop(child, None) if child else doc.pop(parent, None)
print(json.dumps(doc))' "$tmp/original.json" "$keys" > "$tmp/without.json"
  if ! commit "$tmp/without.json"; then bad "$step: document without it was rejected"; continue; fi
  check "$step: deploy after removal" "$deploy" --apply --state "$state"
  check "$step: manifest entries dropped" test -z "$(owned "$step")"
  # A restored distro file may exist again; it must not carry OEG's header.
  for p in $paths; do
    case $p in
      */dnsmasq.d/oeg.conf|*/swanctl/conf.d/oeg*.conf)  # OEG-only: must be gone
        check "$step: $p removed" test ! -e "$p" ;;
      *)
        if [ -f "$p" ] && grep -q 'Emitted by oeg' "$p"; then bad "$step: $p still holds OEG config"
        else ok "$step: $p removed or restored"; fi ;;
    esac
  done
  for p in $others; do check "$step: left $p alone" test -e "$p"; done
  if [ -n "$unit" ]; then
    check "$unit is stopped" bash -c '! systemctl is-active --quiet "$1"' _ "$unit"
    check "$unit is disabled" bash -c '! systemctl is-enabled --quiet "$1"' _ "$unit"
  fi
  if [ "$step" = vpn ] && have swanctl; then  # not documented upstream: confirm
    check 'vpn: removed connections are unloaded from charon' \
      bash -c 'out=$(swanctl --list-conns) && [ -z "$out" ]'
  fi
  restore
  [ -z "$unit" ] || check "$unit is active again after re-adding" systemctl is-active "$unit"
done

exit "$fail"

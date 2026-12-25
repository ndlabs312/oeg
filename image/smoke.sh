#!/usr/bin/env bash
# Offline smoke boot check for the image recipe.
#
# Runs build-image.sh in --print-plan mode, checks that the plan names the
# suite, the pinned/unpinned label and the three service units, and checks the
# shell syntax of every script and the static content of the overlay. Needs no
# root, no network and no debootstrap. It does NOT prove the guest boots.
set -euo pipefail
usage() {
  cat <<'EOF'
Usage: smoke.sh [--help]

Offline only: shell syntax, --print-plan output, overlay content checks.
Exit 0 when every check passes, 1 on the first failure.
EOF
}
case "${1:-}" in
  --help|-h) usage; exit 0;;
  '') ;;
  *) usage >&2; exit 2;;
esac

oeg=$(cd "$(dirname "$0")/.." && pwd)
fail=0
check() { # check NAME CONDITION...
  local name=$1; shift
  if "$@"; then printf '  ok   %s\n' "$name"; else printf '  FAIL %s\n' "$name"; fail=1; fi
}
contains() { grep -q -- "$2" "$1"; }
not_contains() { ! grep -qi -- "$2" "$1"; }

echo '== Shell syntax =='
for script in "$oeg"/image/*.sh "$oeg"/packaging/*.sh "$oeg"/scripts/*.sh; do
  check "bash -n $(basename "$script")" bash -n "$script"
done

echo '== Image plan (unpinned) =='
plan=$(bash "$oeg/image/build-image.sh" --print-plan)
check 'plan reports UNPINNED' grep -q 'UNPINNED' <<<"$plan"
check 'plan names suite' grep -q 'suite:        bookworm' <<<"$plan"
for unit in oeg-configd.service oeg-firstboot.service oeg-netd.service; do
  check "plan enables $unit" grep -q -- "$unit" <<<"$plan"
done
check 'plan lists frr' grep -q 'frr' <<<"$plan"
check 'plan lists charon-systemd' grep -q 'charon-systemd' <<<"$plan"

echo '== Image plan (pinned) =='
pinned=$(bash "$oeg/image/build-image.sh" --snapshot 20240101T000000Z --print-plan)
check 'pinned plan reports PINNED' grep -q 'PINNED @ 20240101T000000Z' <<<"$pinned"
check 'pinned plan uses snapshot mirror' \
  grep -q 'snapshot.debian.org/archive/debian/20240101T000000Z' <<<"$pinned"
check 'bad snapshot rejected' \
  bash -c "! bash '$oeg/image/build-image.sh' --snapshot 2024-01-01 --print-plan 2>/dev/null"
check 'bad suite rejected' \
  bash -c "! bash '$oeg/image/build-image.sh' --suite 'Bad/Name' --print-plan 2>/dev/null"
check 'no action rejected' \
  bash -c "! bash '$oeg/image/build-image.sh' 2>/dev/null"

echo '== Live/install ISO recipe =='
iso_plan=$(bash "$oeg/image/build-iso.sh" --print-plan)
check 'plan names the install payload' grep -q 'install/rootfs.squashfs' <<<"$iso_plan"
check 'menu offers install' grep -q '^menuentry "Install OpenEdge Gate to disk"' "$oeg/image/iso/grub.cfg"
check 'live stays the default' grep -qx 'set default=0' "$oeg/image/iso/grub.cfg"
for tool in dosfstools e2fsprogs fdisk grub-efi-amd64-bin grub-pc-bin squashfs-tools; do
  check "live ISO carries $tool" grep -qx "$tool" "$oeg/image/packages-live.txt"
done
check 'installer is executable' test -x "$oeg/image/iso/overlay/usr/lib/oeg-live/install-to-disk"

echo '== Overlay units =='
sysdir="$oeg/image/overlay/etc/systemd/system"
check 'configd runs as oeg' grep -qx 'User=oeg' "$sysdir/oeg-configd.service"
check 'configd restricts write paths' grep -q 'ReadWritePaths=/var/lib/oeg' "$sysdir/oeg-configd.service"
check 'firstboot is oneshot + RemainAfterExit' \
  bash -c "grep -qx 'Type=oneshot' '$sysdir/oeg-firstboot.service' && grep -qx 'RemainAfterExit=yes' '$sysdir/oeg-firstboot.service'"
check 'firstboot runs before configd' grep -qx 'Before=oeg-configd.service' "$sysdir/oeg-firstboot.service"
check 'firstboot skips when complete' \
  grep -qx 'ConditionPathExists=!/var/lib/oeg/firstboot-complete' "$sysdir/oeg-firstboot.service"
check 'netd has CAP_NET_ADMIN' grep -qx 'CapabilityBoundingSet=CAP_NET_ADMIN' "$sysdir/oeg-netd.service"
check 'netd keeps NoNewPrivileges' grep -qx 'NoNewPrivileges=yes' "$sysdir/oeg-netd.service"
check 'netd runs after firstboot' grep -qE '^After=.*\boeg-firstboot\.service\b' "$sysdir/oeg-netd.service"

echo '== Overlay hygiene =='
check 'ssh denies password auth' \
  grep -qx 'PasswordAuthentication no' "$oeg/image/overlay/etc/ssh/sshd_config.d/90-oeg.conf"
check 'ssh denies root login' \
  grep -qx 'PermitRootLogin no' "$oeg/image/overlay/etc/ssh/sshd_config.d/90-oeg.conf"
check 'sysctl enables forwarding' \
  grep -qx 'net.ipv4.ip_forward = 1' "$oeg/image/overlay/etc/sysctl.d/90-oeg.conf"
check 'no vendor string in overlay' \
  bash -c "! grep -rqi -e vendor-name '$oeg/image/overlay'"

echo '== netd wrapper =='
wrapper="$oeg/image/overlay/usr/lib/oeg/oeg-netd"
check 'wrapper is executable' test -x "$wrapper"
check 'wrapper execs python module' grep -q 'exec /usr/bin/python3 -m oeg.netd' "$wrapper"

echo
if ((fail)); then echo 'smoke: FAILED'; exit 1; fi
echo 'smoke: all offline checks passed (guest boot NOT verified)'

#!/usr/bin/env bash
# Strip per-machine identity from a staging root before it is exported.
#
# Usage: sanitize-rootfs.sh STAGE_DIR
#
# STAGE_DIR must hold the marker file .oeg-staging-root, which only the image
# builder (or a test) creates, and must have no mounts beneath it. Operator
# access (authorized_keys, password hashes) is left alone.
set -euo pipefail

die() { echo "sanitize-rootfs: $*" >&2; exit 1; }

[[ $# -eq 1 && -n $1 ]] || die 'usage: sanitize-rootfs.sh STAGE_DIR'
[[ -d $1 && ! -L ${1%/} ]] || die "not a real directory: $1"
root=$(realpath -e -- "$1")
[[ $root != / ]] || die 'refusing to sanitize /'
[[ -f $root/.oeg-staging-root && ! -L $root/.oeg-staging-root ]] \
  || die "no .oeg-staging-root marker in $root"
while read -r _ _ _ _ target _; do
  target=$(printf '%b' "$target")
  [[ $target != "$root"/* ]] || die "something is mounted beneath the stage: $target"
done < /proc/self/mountinfo

# Every directory we touch must resolve inside the stage: a symlinked directory
# would redirect removals to the host. All are checked before anything changes.
for dir in etc etc/ssh etc/oeg var/log var/lib/dbus var/lib/systemd; do
  if [[ -e $root/$dir || -L $root/$dir ]]; then
    real=$(realpath -e -- "$root/$dir") || die "dangling directory link: $dir"
    [[ $real == "$root"/* && -d $real ]] || die "$dir resolves outside the stage"
  fi
done
[[ -d $root/etc ]] || die "no etc directory in $root"

# rm removes a symlink itself, never its target.
shopt -s nullglob
rm -f -- "$root"/etc/ssh/ssh_host_* \
  "$root"/etc/oeg/api.token "$root"/etc/oeg/api.token.tmp \
  "$root"/var/lib/systemd/random-seed "$root"/var/lib/systemd/credential.secret

# debootstrap's log records the fingerprints of the host keys removed above.
rm -f -- "$root"/var/log/bootstrap.log

# A dbus machine-id that is a link to /etc/machine-id carries no identity.
[[ -L $root/var/lib/dbus/machine-id ]] || rm -f -- "$root/var/lib/dbus/machine-id"

# Empty file: systemd fills it on boot. Recreate rather than truncate, so that
# neither a symlink nor a hard link is written through.
rm -f -- "$root/etc/machine-id"
: > "$root/etc/machine-id"
chmod 0444 "$root/etc/machine-id"

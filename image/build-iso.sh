#!/usr/bin/env bash
# OpenEdge Gate USB/optical ISO: live session and offline disk installer.
#
# Debian rootfs -> SquashFS -> live-boot initramfs -> GRUB hybrid ISO. Needs
# root with mount permission; no loop devices. The inputs are clean: there is no
# lab-access option, seed, credential or host key in the result.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: build-iso.sh [--suite CODENAME] [--snapshot YYYYMMDDTHHMMSSZ]
                    (--print-plan | --build OUTPUT_DIR)

  --print-plan      print what would happen; no root, no network
  --build DIR       write oeg-live.iso, MANIFEST and SHA256SUMS into DIR
                    (requires root, downloads; set TMPDIR to a filesystem that
                    allows device nodes)

The ISO boots "Try (live)" by default, "Install to disk" (a wizard that asks
before erasing) or "Try (live, copy to RAM)". OEG_SOURCE_REVISION overrides the
source revision recorded in the build metadata.
USAGE
}

snapshot= suite=bookworm action= output=
while (($#)); do
  case "$1" in
    --help|-h) usage; exit 0;;
    --snapshot) (($# >= 2)) || { usage >&2; exit 2; }; snapshot=$2; shift 2;;
    --suite) (($# >= 2)) || { usage >&2; exit 2; }; suite=$2; shift 2;;
    --print-plan) action=plan; shift;;
    --build) (($# >= 2)) || { usage >&2; exit 2; }; action=build; output=$2; shift 2;;
    *) usage >&2; exit 2;;
  esac
done
[[ $suite =~ ^[a-z][a-z0-9-]*$ ]] || { echo 'Invalid suite' >&2; exit 2; }
if [[ -n $snapshot ]]; then
  [[ $snapshot =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || { echo 'Invalid snapshot timestamp' >&2; exit 2; }
  mirror="http://snapshot.debian.org/archive/debian/$snapshot"
  label="PINNED @ $snapshot"
else
  mirror=http://deb.debian.org/debian
  label=UNPINNED
fi
[[ -n $action ]] || { usage >&2; exit 2; }

base=$(cd "$(dirname "$0")/.." && pwd)
mapfile -t packages < <(cat "$base/image/packages.txt" "$base/image/packages-live.txt" | sed '/^[[:space:]]*\(#\|$\)/d')
include=$(IFS=,; echo "${packages[*]}")
units=(oeg-configd.service oeg-firstboot.service oeg-netd.service oeg-deploy.service oeg-runtime-apply.service oeg-hostkeys.service)

if [[ $action == plan ]]; then
  printf 'OpenEdge Gate live ISO plan\n'
  printf '  pin:       %s\n  suite:     %s (Debian, amd64)\n  mirror:    %s\n' "$label" "$suite" "$mirror"
  printf '  packages:  %s\n' "$include"
  printf '  payload:   shared with build-image.sh (image/lib-rootfs.sh) + image/iso/overlay\n'
  printf '  install:   install/rootfs.squashfs + payload.json (SHA-256), separate sanitized system\n'
  printf '  clean:     no seed (example only), no credentials, identity sanitized\n'
  printf '  enable:    %s\n' "${units[*]}"
  printf '  boot:      GRUB hybrid ISO (BIOS + UEFI + raw USB), live, disk install and copy-to-RAM entries; no Secure Boot\n'
  printf '  outputs:   oeg-live.iso, MANIFEST, SHA256SUMS\n'
  exit 0
fi

[[ $(id -u) -eq 0 ]] || { echo 'Build requires root' >&2; exit 1; }
for tool in debootstrap mksquashfs grub-mkrescue xorriso mformat mount umount mountpoint chroot sha256sum; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
done
for platform in i386-pc x86_64-efi; do
  [[ -d /usr/lib/grub/$platform ]] || { echo "Missing GRUB platform: $platform" >&2; exit 1; }
done
mkdir -p "$output"
output=$(cd "$output" && pwd)
for artifact in oeg-live.iso MANIFEST SHA256SUMS; do
  [[ ! -e $output/$artifact ]] || { echo "Refusing to overwrite $output/$artifact" >&2; exit 1; }
done

work=$(mktemp -d -t oeg-iso.XXXXXXXX)
root="$work/root" tree="$work/iso" target="$work/install-root"
cleanup() {
  local status=$?
  trap - EXIT
  for m in "$root/dev" "$root/proc" "$target/dev" "$target/proc"; do
    if mountpoint -q "$m" && ! umount -R "$m"; then
      echo "Could not unmount $m. Leaving $work for recovery." >&2
      exit 1
    fi
  done
  rm -rf --one-file-system "$work"
  exit $status
}
trap cleanup EXIT
chmod 0755 "$work"

mkdir -p "$root" "$tree/live" "$tree/boot/grub" "$tree/install"
debootstrap --arch=amd64 --variant=minbase --include="$include" "$suite" "$root" "$mirror"

. "$base/image/lib-rootfs.sh"
stage_oeg_payload "$root" "$base"

mount_chroot() {
  mount -t proc proc "$1/proc"
  mount --rbind /dev "$1/dev"
  mount --make-rslave "$1/dev"
}
umount_chroot() {
  umount -R "$1/dev"
  umount "$1/proc"
}
sanitize() {
  : > "$1/.oeg-staging-root"
  bash "$base/image/sanitize-rootfs.sh" "$1"
  rm -f "$1/.oeg-staging-root"
}

# The installed system is a separate copy, taken before any live-only file is
# added. It is never made from a running live session.
cp -a "$root" "$target"
mv "$target/etc/oeg/seed.json" "$target/usr/share/oeg/seed.example.json"
printf 'installed by the OpenEdge Gate ISO\n' > "$target/etc/oeg/installed"
# Same first-boot setup as the live session; the installer itself stays out.
for file in usr/lib/oeg-live/console-setup usr/lib/oeg-live/network-setup \
    etc/systemd/system/getty@tty1.service.d/10-oeg-live.conf \
    etc/systemd/system/serial-getty@ttyS0.service.d/10-oeg-live.conf; do
  install -D -m "$(stat -c %a "$base/image/iso/overlay/$file")" \
    "$base/image/iso/overlay/$file" "$target/$file"
done
cp -a --no-preserve=ownership "$base/image/install-overlay/." "$target/"
printf '# written by the installer\n' > "$target/etc/fstab"
# debootstrap copied the build host's resolver configuration.
: > "$target/etc/resolv.conf"
mkdir -p "$target/etc/initramfs-tools/conf.d" "$target/boot/efi"
printf 'RESUME=none\n' > "$target/etc/initramfs-tools/conf.d/resume"
mount_chroot "$target"
chroot "$target" dpkg --purge live-boot live-boot-doc live-boot-initramfs-tools
chroot "$target" systemctl enable "${units[@]}" serial-getty@ttyS0.service
chroot "$target" update-initramfs -u
chroot "$target" apt-get clean
umount_chroot "$target"
sanitize "$target"
cp -a --no-preserve=ownership "$base/image/iso/overlay/." "$root/"

# The workshop seed assigns fixed addresses to eth0/eth1. A live session on
# unknown hardware must not; ship it as an example only.
mv "$root/etc/oeg/seed.json" "$root/usr/share/oeg/seed.example.json"
printf '# live session: no disks are mounted\n' > "$root/etc/fstab"
# Without this, mkinitramfs embeds whatever swap the build host has.
mkdir -p "$root/etc/initramfs-tools/conf.d"
printf 'RESUME=none\n' > "$root/etc/initramfs-tools/conf.d/resume"

mount_chroot "$root"
chroot "$root" systemctl enable "${units[@]}"
chroot "$root" update-initramfs -u
chroot "$root" apt-get clean
umount_chroot "$root"
sanitize "$root"

kernels=("$root"/boot/vmlinuz-*) initrds=("$root"/boot/initrd.img-*)
[[ ${#kernels[@]} -eq 1 && -f ${kernels[0]} && ${#initrds[@]} -eq 1 && -f ${initrds[0]} ]] \
  || { echo 'Expected exactly one kernel and initramfs' >&2; exit 1; }
cp "${kernels[0]}" "$tree/live/vmlinuz"
cp "${initrds[0]}" "$tree/live/initrd.img"
cp "$base/image/iso/grub.cfg" "$tree/boot/grub/grub.cfg"
mksquashfs "$root" "$tree/live/filesystem.squashfs" -comp zstd -noappend -quiet -no-progress
mksquashfs "$target" "$tree/install/rootfs.squashfs" -comp zstd -noappend -quiet -no-progress

revision=${OEG_SOURCE_REVISION:-}
if [[ -z $revision ]] && command -v git >/dev/null; then
  revision=$(git -c safe.directory='*' -C "$base" rev-parse HEAD 2>/dev/null || true)
  [[ -z $revision || -z $(git -c safe.directory='*' -C "$base" status --porcelain 2>/dev/null) ]] \
    || revision+=-dirty
fi
payload_sha=$(sha256sum "$tree/install/rootfs.squashfs" | cut -d' ' -f1)
payload_size=$(stat -c %s "$tree/install/rootfs.squashfs")
expanded=$(du -s --block-size=1 "$target" | cut -f1)
awk '/^Package: /{p=$2} /^Version: /{v=$2} /^Status: /{s=$0} /^$/{if (s ~ / installed$/) print p "\t" v; s=""}
     END{if (s ~ / installed$/) print p "\t" v}' "$target/var/lib/dpkg/status" \
  | LC_ALL=C sort > "$tree/install/packages.txt"
printf '{"sha256": "%s", "size": %s, "expanded_bytes": %s, "source_revision": "%s"}\n' \
  "$payload_sha" "$payload_size" "$expanded" "${revision:-unknown}" > "$tree/install/payload.json"

grub-mkrescue -o "$work/oeg-live.iso" "$tree" -- -volid OEG_LIVE

{
  printf '# pinned: %s\nSuite: %s\nMirror: %s\nArchitecture: amd64\n' "${snapshot:-no}" "$suite" "$mirror"
  printf 'Built: %s\nSource revision: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${revision:-unknown}"
  printf '# Install payload:\n'
  cat "$tree/install/payload.json"
  printf '# Install packages:\n'
  cat "$tree/install/packages.txt"
  printf '# Payload:\n'
  (cd "$root" && find usr/lib/python3/dist-packages/oeg usr/share/oeg usr/lib/oeg -type f -print0 \
    | LC_ALL=C sort -z | xargs -0 sha256sum)
  printf '# Packages:\n'
  awk '/^Package: /{p=$2} /^Version: /{print p "\t" $2}' "$root/var/lib/dpkg/status" | LC_ALL=C sort
} > "$work/MANIFEST"
cp "$work/oeg-live.iso" "$work/MANIFEST" "$output/"
(cd "$output" && sha256sum oeg-live.iso MANIFEST > SHA256SUMS)
echo "Created $output/oeg-live.iso"

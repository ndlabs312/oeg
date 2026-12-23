#!/usr/bin/env bash
# OpenEdge Gate live USB/optical ISO (live session only, no installer).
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
  printf '  clean:     no seed (example only), no credentials, identity sanitized\n'
  printf '  enable:    %s\n' "${units[*]}"
  printf '  boot:      GRUB hybrid ISO (BIOS + UEFI + raw USB), guided live gateway setup, no Secure Boot\n'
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
root="$work/root" tree="$work/iso"
cleanup() {
  local status=$?
  trap - EXIT
  for m in dev proc; do
    if mountpoint -q "$root/$m" && ! umount -R "$root/$m"; then
      echo "Could not unmount $root/$m. Leaving $work for recovery." >&2
      exit 1
    fi
  done
  rm -rf --one-file-system "$work"
  exit $status
}
trap cleanup EXIT
chmod 0755 "$work"

mkdir -p "$root" "$tree/live" "$tree/boot/grub"
debootstrap --arch=amd64 --variant=minbase --include="$include" "$suite" "$root" "$mirror"

. "$base/image/lib-rootfs.sh"
stage_oeg_payload "$root" "$base"
cp -a --no-preserve=ownership "$base/image/iso/overlay/." "$root/"

# The workshop seed assigns fixed addresses to eth0/eth1. A live session on
# unknown hardware must not; ship it as an example only.
mv "$root/etc/oeg/seed.json" "$root/usr/share/oeg/seed.example.json"
printf '# live session: no disks are mounted\n' > "$root/etc/fstab"
# Without this, mkinitramfs embeds whatever swap the build host has.
mkdir -p "$root/etc/initramfs-tools/conf.d"
printf 'RESUME=none\n' > "$root/etc/initramfs-tools/conf.d/resume"

mount -t proc proc "$root/proc"
mount --rbind /dev "$root/dev"
mount --make-rslave "$root/dev"
chroot "$root" systemctl enable "${units[@]}"
chroot "$root" update-initramfs -u
chroot "$root" apt-get clean
umount -R "$root/dev"
umount "$root/proc"

: > "$root/.oeg-staging-root"
bash "$base/image/sanitize-rootfs.sh" "$root"
rm -f "$root/.oeg-staging-root"

kernels=("$root"/boot/vmlinuz-*) initrds=("$root"/boot/initrd.img-*)
[[ ${#kernels[@]} -eq 1 && -f ${kernels[0]} && ${#initrds[@]} -eq 1 && -f ${initrds[0]} ]] \
  || { echo 'Expected exactly one kernel and initramfs' >&2; exit 1; }
cp "${kernels[0]}" "$tree/live/vmlinuz"
cp "${initrds[0]}" "$tree/live/initrd.img"
cp "$base/image/iso/grub.cfg" "$tree/boot/grub/grub.cfg"
mksquashfs "$root" "$tree/live/filesystem.squashfs" -comp zstd -noappend -quiet -no-progress
grub-mkrescue -o "$work/oeg-live.iso" "$tree" -- -volid OEG_LIVE

{
  printf '# pinned: %s\nSuite: %s\nMirror: %s\nArchitecture: amd64\n' "${snapshot:-no}" "$suite" "$mirror"
  printf 'Built: %s\n# Payload:\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  (cd "$root" && find usr/lib/python3/dist-packages/oeg usr/share/oeg usr/lib/oeg -type f -print0 \
    | LC_ALL=C sort -z | xargs -0 sha256sum)
  printf '# Packages:\n'
  awk '/^Package: /{p=$2} /^Version: /{print p "\t" $2}' "$root/var/lib/dpkg/status" | LC_ALL=C sort
} > "$work/MANIFEST"
cp "$work/oeg-live.iso" "$work/MANIFEST" "$output/"
(cd "$output" && sha256sum oeg-live.iso MANIFEST > SHA256SUMS)
echo "Created $output/oeg-live.iso"
